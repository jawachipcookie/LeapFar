/**
 * Read-Only Main-World Network Payload Interceptor (`net_interceptor.js`)
 * Captures SuperLeap & Dora JSON responses without mutating requests/responses or scraping brittle DOM tables.
 */
(function () {
  if (window.__LEAPFAR_NET_INTERCEPTOR_INSTALLED) return;
  window.__LEAPFAR_NET_INTERCEPTOR_INSTALLED = true;

  const RELEVANT_PATTERNS = [/\/lead/i, /\/record/i, /\/activities/i, /\/timeline/i, /dora/i, /\/api\/context/i];

  function isRelevantUrl(urlStr) {
    if (!urlStr) return false;
    return RELEVANT_PATTERNS.some((rx) => rx.test(String(urlStr)));
  }

  function detectCrmSource(urlStr) {
    return /dora/i.test(String(urlStr)) ? "dora" : "superleap";
  }

  const origFetch = window.fetch;
  if (typeof origFetch === "function") {
    window.fetch = async function (...args) {
      const response = await origFetch.apply(this, args);
      try {
        const reqUrl = typeof args[0] === "string" ? args[0] : (args[0] && args[0].url) || "";
        if (isRelevantUrl(reqUrl)) {
          const ct = (response.headers && response.headers.get("content-type")) || "";
          if (ct.includes("application/json")) {
            response
              .clone()
              .json()
              .then((jsonData) => {
                window.postMessage(
                  {
                    __leapfar_net: true,
                    crmSource: detectCrmSource(reqUrl),
                    url: reqUrl,
                    payload: jsonData
                  },
                  "*"
                );
              })
              .catch(() => {});
          }
        }
      } catch (_) {}
      return response;
    };
  }

  const origOpen = XMLHttpRequest.prototype.open;
  const origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    this.__leapfarUrl = url;
    return origOpen.call(this, method, url, ...rest);
  };
  XMLHttpRequest.prototype.send = function (...args) {
    this.addEventListener("load", function () {
      try {
        const u = this.__leapfarUrl || "";
        if (!isRelevantUrl(u)) return;
        const ct = this.getResponseHeader("content-type") || "";
        if (ct.includes("application/json") && this.responseText) {
          const parsed = JSON.parse(this.responseText);
          window.postMessage(
            {
              __leapfar_net: true,
              crmSource: detectCrmSource(u),
              url: u,
              payload: parsed
            },
            "*"
          );
        }
      } catch (_) {}
    });
    return origSend.apply(this, args);
  };
})();
