/* Which name the site wears. Loaded synchronously in <head> so the page never paints the wrong one.
   Change DEFAULT to switch the whole site; ?brand=ragbits or ?brand=hostapp overrides it (and is remembered).
   site.js reads window.SITE_BRAND for the header, footer, title, [data-brand-text] and the rabbit's outfit;
   CSS shows .b-hostapp / .b-ragbits blocks by html[data-brand]. */
(function () {
  "use strict";
  var BRANDS = {
    hostapp: { key: "hostapp", name: "hostapp", product: "Hostapp", suffix: "SDK", full: "Hostapp SDK", title: "Hostapp v2" },
    ragbits: { key: "ragbits", name: "ragbits", product: "Ragbits", suffix: "v2", full: "Ragbits v2", title: "Ragbits v2" }
  };
  var DEFAULT = "hostapp";
  var key = null;
  try {
    key = new URLSearchParams(location.search).get("brand");
    if (BRANDS[key]) localStorage.setItem("rb-brand", key);
    else key = localStorage.getItem("rb-brand");
  } catch (e) {}
  var brand = BRANDS[key] || BRANDS[DEFAULT];
  document.documentElement.setAttribute("data-brand", brand.key);
  window.SITE_BRAND = brand;
  window.SITE_BRANDS = BRANDS;
})();
