// Adapted from mx-api-go. See ../NOTICE and ../LICENSE.mx-api-go.
const form = document.querySelector("#contact-form");
const statusBox = document.querySelector("[role=status]");
const translations = new Map();
const responseMessages = new Map([
  [400, "Review the entered values and try again."],
  [401, "Obtain a valid token for this operation and try again."],
  [403, "This site or token is not allowed to perform this operation."],
  [409, "This submission is pending, its result is unknown, or its contents differ. Use the same attempt to check an unchanged inquiry."],
  [413, "The request is too large. Shorten the input and try again."],
  [415, "The server requires an application/json request."],
  [429, "Too many requests. Wait before trying again."],
  [500, "The service could not process the request."],
  [503, "The service is temporarily unavailable."],
]);
let fields = [];
let api;
let attempt;
let busy = false;

const fieldElement = (field) => {
  const id = `field-${field.name}`;
  const wrapper = document.createElement("label");
  wrapper.className = "field";
  wrapper.htmlFor = id;

  const caption = document.createElement("span");
  caption.textContent = field.required ? `${field.label} *` : field.label;
  wrapper.append(caption);

  let input;
  if (field.type === "textarea") {
    input = document.createElement("textarea");
    input.rows = 6;
  } else if (field.type === "select") {
    input = document.createElement("select");
    for (const option of field.options || []) {
      const item = document.createElement("option");
      item.value = option;
      item.textContent = option;
      input.append(item);
    }
  } else {
    input = document.createElement("input");
    input.type = field.type || "text";
  }

  input.id = id;
  input.name = field.name;
  input.placeholder = field.placeholder || "";
  input.value = field.default || "";
  input.required = Boolean(field.required);
  if (field.max_length > 0) {
    input.maxLength = field.max_length;
  }
  wrapper.append(input);

  if (field.help) {
    const help = document.createElement("small");
    help.textContent = field.help;
    wrapper.append(help);
  }

  const error = document.createElement("span");
  error.className = "error";
  wrapper.append(error);
  return wrapper;
};

const renderForm = () => {
  form.replaceChildren();
  for (const field of fields) {
    form.append(fieldElement(field));
  }
};

async function run(action) {
  if (busy) return;
  busy = true;
  const controls = document.querySelectorAll("button, input, textarea, select");
  controls.forEach(node => node.disabled = true);
  let focus;
  statusBox.textContent = "Working…";
  try {
    if (action === "load") {
      api = null;
      const url = new URL(document.querySelector("#url").value);
      if (url.protocol !== "https:") throw Error();
      const response = await fetch(url, {redirect: "error", credentials: "omit"});
      if (!response.ok) throw Error();
      const schema = await response.json();
      const base = new URL(schema.apiBasePath, url.origin);
      if (base.origin !== url.origin) throw Error();
      fields = schema.fields;
      renderForm();
      api = base.href;
      attempt = null;
      statusBox.textContent = schema.version;
      return;
    }
    if (!api) {
      statusBox.textContent = "Load the schema first.";
      return;
    }
    const send = action === "sendmail";
    const token = document.getElementById(action);
    if (!token.value) {
      statusBox.textContent = "Enter a token for this operation.";
      return;
    }
    const headers = {"Content-Type": "application/json", Authorization: "Bearer " + token.value};
    const body = JSON.stringify(Object.fromEntries(fields.map(({name}) =>
      [name, document.getElementById("field-" + name).value])));
    if (send) {
      token.value = "";
      if (attempt?.body !== body) attempt = {body, key: crypto.randomUUID()};
      headers["Idempotency-Key"] = attempt.key;
    }
    const response = await fetch(api + "/" + action, {
      method: "POST", body, headers, redirect: "error", credentials: "omit"
    });
    const contentType = response.headers.get("Content-Type") || "";
    const result = contentType.toLowerCase().startsWith("application/json")
      ? await response.json().catch(() => null)
      : null;
    for (const {name} of fields) {
      const input = document.getElementById("field-" + name);
      const error = result?.errors?.[name];
      input.parentElement.querySelector(".error").textContent =
        error ? translations.get(error.code) || error.message : "";
      if (error && !focus) focus = input;
    }
    const retry = response.headers.get("Retry-After");
    const message = responseMessages.get(response.status) || `Request failed (HTTP ${response.status}).`;
    const uncertain = send && response.status === 503 ? " Submission status may be unknown." : "";
    if (response.status === 200 && result?.status !== "Ok") {
      statusBox.textContent = send ? "Unexpected response. Submission status may be unknown." : "Unexpected response from the service.";
    } else {
      statusBox.textContent = response.status === 200
        ? (send ? "お問い合わせを受け付けました" : "Valid")
        : message + uncertain + (retry ? " Retry after " + retry + " seconds." : "");
    }
  } catch {
    statusBox.textContent = action === "sendmail"
      ? "Request failed. Submission status may be unknown."
      : "The service could not be reached.";
  } finally {
    controls.forEach(node => node.disabled = false);
    busy = false;
    focus?.focus();
  }
}
document.querySelector("#load").onclick = () => run("load");
document.querySelector("#check").onclick = () => run("validate");
document.querySelector("#send").onclick = () => run("sendmail");
document.querySelector("#reset").onclick = () => { attempt = null; renderForm(); statusBox.textContent = ""; };
form.addEventListener("submit", event => event.preventDefault());
