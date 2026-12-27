// Google Analytics 4. The measurement ID lives in the page's `ga-id` meta tag,
// so the site ships no third-party request at all until a real ID is filled in.
(function () {
  'use strict';

  const id = (document.querySelector('meta[name="ga-id"]')?.content || '').trim();
  if (!/^G-[A-Z0-9]{6,}$/.test(id) || /X{4,}/.test(id)) return;

  const script = document.createElement('script');
  script.async = true;
  script.src = 'https://www.googletagmanager.com/gtag/js?id=' + encodeURIComponent(id);
  document.head.append(script);

  window.dataLayer = window.dataLayer || [];
  window.gtag = function gtag() {
    window.dataLayer.push(arguments);
  };
  window.gtag('js', new Date());
  window.gtag('config', id, { anonymize_ip: true });
})();
