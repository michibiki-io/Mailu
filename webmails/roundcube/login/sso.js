(() => {
  const form = document.getElementById('mailu-sso');
  try {
    form.elements._timezone.value = Intl.DateTimeFormat().resolvedOptions().timeZone || '';
  } catch {
    // Continue with Roundcube's default if the browser cannot resolve a time zone.
  }
  form.submit();
})();
