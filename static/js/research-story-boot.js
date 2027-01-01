(function () {
  try {
    if (new URLSearchParams(window.location.search).get('present') !== '1') return;
    var root = document.documentElement;
    root.classList.add('story-pending');

    var observer = null;
    var clear = function () {
      root.classList.remove('story-pending');
      if (observer) {
        observer.disconnect();
        observer = null;
      }
    };
    var revealWhenReady = function () {
      var story = document.getElementById('story-mode');
      if (story && story.classList.contains('is-open')) clear();
    };

    observer = new MutationObserver(revealWhenReady);
    observer.observe(root, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ['class'],
    });

    document.addEventListener('odysseus-story-open', clear, { once: true });
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', revealWhenReady, { once: true });
    } else {
      revealWhenReady();
    }

    window.setTimeout(clear, 1200);
  } catch (_) {
  }
})();
