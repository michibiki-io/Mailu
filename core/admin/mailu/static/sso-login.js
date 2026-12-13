(() => {
    const login = document.querySelector('#login-controls');
    const form = login.querySelector('form');
    const oidc = login.querySelector('#oidc-login');
    const controls = login.querySelectorAll('[data-login-control]');
    const status = login.querySelector('[role="status"]');
    let pending = false;

    function setPending(active) {
        pending = active !== null;
        for (const control of controls) {
            control.classList.toggle('disabled', pending);
            if (pending) {
                control.setAttribute('aria-disabled', 'true');
            } else {
                control.removeAttribute('aria-disabled');
            }
            control.querySelector('.fa-spinner').classList.toggle('d-none', control !== active);
        }
        status.textContent = pending ? status.dataset.pendingMessage : '';
    }

    function handleActivation(event) {
        const control = event.target.closest('[data-login-control]');
        if (!control) {
            return;
        }
        if (pending) {
            event.preventDefault();
        } else if (control === oidc && !event.defaultPrevented && event.button === 0
                    && !event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey) {
            setPending(oidc);
        }
    }

    login.addEventListener('click', handleActivation);
    login.addEventListener('auxclick', handleActivation);

    form.addEventListener('submit', (event) => {
        if (pending) {
            event.preventDefault();
        } else if (!event.defaultPrevented && event.submitter) {
            // Keep the first submitter in the form data so Mailu can choose the destination.
            setPending(event.submitter);
        }
    });

    window.addEventListener('pageshow', (event) => {
        if (event.persisted) {
            setPending(null);
        }
    });
})();
