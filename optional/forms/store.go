package main

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"time"
)

// Both rolling windows are checked before either is charged. A failure
// counter is read-only on admission and incremented on completion.
const window = `
local t=redis.call('TIME')
local now=t[1]*1000000+t[2]
local span=tonumber(ARGV[1])
local retry=0
for i,key in ipairs(KEYS) do
 redis.call('ZREMRANGEBYSCORE',key,'-inf',now-span*1000000)
 local cap=tonumber(ARGV[i+1])
 local cost=math.max(1,tonumber(ARGV[i+3]))
 local overflow=redis.call('ZCARD',key)+cost-cap
 if cap>0 and overflow>0 then
  local first=redis.call('ZRANGE',key,overflow-1,overflow-1,'WITHSCORES')
  retry=math.max(retry,math.ceil(span-(now-first[2])/1000000))
 end
end
if retry>0 then return retry end
for i,key in ipairs(KEYS) do
 for j=1,tonumber(ARGV[i+3]) do
  redis.call('ZADD',key,now,ARGV[6]..':'..j)
 end
 redis.call('EXPIRE',key,span)
end
return 0`

func (s *Service) limit(ctx context.Context, keys []string, seconds, a, b, x, y int) result {
	n, e := s.db.Eval(ctx, window, keys, seconds, a, b, x, y, rand.Text()).Int()
	if e != nil {
		return status(503)
	}
	if n > 0 {
		return limited(n)
	}
	return result{}
}

const reserve = `
local old=redis.call('GET',KEYS[1])
if not old then
 redis.call('SET',KEYS[1],ARGV[1],'EX',ARGV[3])
 return 0
end
if old==ARGV[2] then return 200 end
return 409`
const finish = `
if redis.call('GET',KEYS[1])~=ARGV[1] then return 0 end
if ARGV[2]=='' then return redis.call('DEL',KEYS[1]) end
redis.call('SET',KEYS[1],ARGV[2],'KEEPTTL')
return 1`

func (s *Service) submit(f *Form, key string, values map[string]string) result {
	deadline := time.Now().Add(30 * time.Second)
	ctx, cancel := context.WithDeadline(context.Background(), deadline)
	defer cancel()
	k := fmt.Sprintf("key:%s:%x", f.ID, sha256.Sum256([]byte(key)))
	data, _ := json.Marshal(values)
	done := fmt.Sprintf("ok:%x", sha256.Sum256(data))
	owner := rand.Text()
	if key != "" {
		code, e := s.db.Eval(ctx, reserve, []string{k}, owner, done, f.Security.Idempotency.TTL).Int()
		if e != nil {
			return status(503)
		}
		if code == 200 {
			return result{code: 200, outcome: "replayed"}
		}
		if code != 0 {
			return status(code)
		}
	}
	complete := func(res result, state string) result {
		if key != "" {
			n, e := s.db.Eval(ctx, finish, []string{k}, owner, state).Int()
			if e != nil || n != 1 {
				return result{code: 503, outcome: "reservation_update_failed"}
			}
		}
		return res
	}
	msg, e := f.render(values)
	if e != nil {
		return complete(status(500), "")
	}
	// SMTP must hand back its result while Redis can still record or release
	// the reservation within the overall deadline.
	smtpCtx, stopSMTP := context.WithDeadline(ctx, deadline.Add(-2*time.Second))
	defer stopSMTP()
	if smtpCtx.Err() != nil {
		return complete(status(503), "")
	}
	n := len(f.Mail.Recipients)
	if res := s.limit(smtpCtx, []string{"hour:" + f.ID, "global"}, 3600, f.Security.Rate.Hour, s.Limits.Hour, n, n); res.code != 0 {
		return complete(res, "")
	}
	switch s.deliver(smtpCtx, &f.Mail, msg) {
	case accepted:
		return complete(result{code: 200, outcome: "queued"}, done)
	case rejected:
		return complete(result{code: 503, outcome: "smtp_rejected"}, "")
	default:
		return result{code: 503, outcome: "smtp_uncertain"}
	}
}
