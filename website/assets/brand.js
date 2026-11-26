/* The name the site wears. Loaded synchronously in <head> so the page never paints without it.
   site.js reads window.SITE_BRAND for the header, footer, title and [data-brand-text]. */
(function () {
  "use strict";
  var brand = { key: "ragbits", name: "ragbits", product: "Ragbits", suffix: "v2", full: "Ragbits v2", title: "Ragbits v2" };
  document.documentElement.setAttribute("data-brand", brand.key);
  window.SITE_BRAND = brand;
})();
