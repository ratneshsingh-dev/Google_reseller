// Spinner shown while a page is loading or refreshing, and while any request is in flight.
(function () {
  let pending = 0, loaded = false, timer = null, box = null;

  const style = document.createElement('style');
  style.textContent =
    '#page-loader{position:fixed;inset:0;z-index:9999;display:flex;align-items:center;justify-content:center;pointer-events:none}' +
    '#page-loader[hidden]{display:none}' +
    '#page-loader div{display:flex;align-items:center;gap:.7rem;padding:.8rem 1.2rem;border-radius:999px;background:rgba(18,24,41,.95);' +
    'border:1px solid rgba(255,255,255,.15);color:#f8fafc;font:500 .9rem Outfit,sans-serif;box-shadow:0 10px 30px rgba(0,0,0,.4)}' +
    '#page-loader i{width:20px;height:20px;border-radius:50%;border:3px solid rgba(255,255,255,.2);border-top-color:#6366f1;animation:page-spin .8s linear infinite}' +
    '@keyframes page-spin{to{transform:rotate(360deg)}}';
  document.head.appendChild(style);

  function show(on) {
    if (!box) {
      if (!document.body) return;
      box = document.createElement('div');
      box.id = 'page-loader';
      box.setAttribute('role', 'status');
      box.innerHTML = '<div><i></i>Loading…</div>';
      document.body.appendChild(box);
    }
    box.hidden = !on;
  }

  function update() {
    const busy = pending > 0 || !loaded;
    if (!busy) { clearTimeout(timer); timer = null; show(false); }
    // A short delay so that quick requests do not make the spinner flash.
    else if (!timer) timer = setTimeout(() => { timer = null; if (pending > 0 || !loaded) show(true); }, 200);
  }

  const realFetch = window.fetch;
  window.fetch = function (...args) {
    pending++; update();
    return realFetch.apply(this, args).finally(() => { pending--; update(); });
  };

  document.addEventListener('DOMContentLoaded', () => show(true));
  window.addEventListener('load', () => { loaded = true; update(); });
})();
