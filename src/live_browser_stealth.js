(() => {
  const proto = Object.getPrototypeOf(navigator);
  try {
    Object.defineProperty(proto, "webdriver", { get: () => false, configurable: true });
  } catch (e) {}
  try {
    Object.defineProperty(proto, "languages", {
      get: () => ["en-US", "en"],
      configurable: true,
    });
  } catch (e) {}
  try {
    const names = [
      "PDF Viewer",
      "Chrome PDF Viewer",
      "Chromium PDF Viewer",
      "Microsoft Edge PDF Viewer",
      "WebKit built-in PDF",
    ];
    const plugins = names.map((name) => ({
      name,
      filename: "internal-pdf-viewer",
      description: "Portable Document Format",
      length: 1,
    }));
    plugins.item = (index) => plugins[index] || null;
    plugins.namedItem = (name) => plugins.find((plugin) => plugin.name === name) || null;
    plugins.refresh = () => {};
    Object.defineProperty(proto, "plugins", { get: () => plugins, configurable: true });
  } catch (e) {}
  try {
    window.chrome = window.chrome || {};
    window.chrome.app = window.chrome.app || { isInstalled: false };
    window.chrome.runtime = window.chrome.runtime || {};
  } catch (e) {}
  try {
    const permissions = navigator.permissions;
    const original = permissions && permissions.query;
    if (original) {
      permissions.query = function (descriptor) {
        if (descriptor && descriptor.name === "notifications") {
          return Promise.resolve({ state: Notification.permission, onchange: null });
        }
        return original.call(this, descriptor);
      };
    }
  } catch (e) {}
})();
