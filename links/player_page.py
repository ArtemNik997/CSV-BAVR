"""HTML5 player page for /watch (Jinja template string)."""

PLAYER_PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{{ company_name }} — video</title>
  <style>
    body { font-family: system-ui, sans-serif; margin: 0; padding: 24px 16px; background: #111; color: #eee; }
    main { max-width: 640px; margin: 0 auto; }
    video { display: block; width: 100%; height: auto; background: #000; }
    #endscreen { margin-top: 16px; padding: 24px; text-align: center; background: #1d1d1d; border-radius: 8px; }
    #endscreen[hidden] { display: none; }
    #endscreen a { color: #7cc4ff; font-size: 1.25rem; }
  </style>
</head>
<body>
  <main>
    <h1>{{ company_name }}</h1>
    <video id="player" width="640" height="360" controls>
      <source src="{{ video_src }}" type="{{ mime_type }}">
      Your browser does not support HTML5 video.
    </video>
    <div id="endscreen" hidden>
      <a href="https://demo.magento.qaddress.com" target="_blank"
         rel="noopener noreferrer">Try our Demo Shop</a>
    </div>
  </main>
  <script>
  (function () {
    var TOKEN = {{ token|tojson }};
    var MIN_REPORT_SECONDS = 5; // the server checks this again

    var video = document.getElementById('player');
    var endscreen = document.getElementById('endscreen');

    var watched = 0;       // seconds of real playback already counted
    var startedAt = null;  // performance.now() when the current stretch began
    var lastSent = 0;      // total seconds in the last report

    function startTimer() {
      if (startedAt === null) startedAt = performance.now();
    }

    function stopTimer() {
      if (startedAt !== null) {
        watched += (performance.now() - startedAt) / 1000;
        startedAt = null;
      }
    }

    function totalWatched() {
      var running = startedAt === null ? 0 : (performance.now() - startedAt) / 1000;
      return watched + running;
    }

    function send(body) {
      var url = '/watch_progress';
      if (navigator.sendBeacon &&
          navigator.sendBeacon(url, new Blob([body], { type: 'application/json' }))) {
        return;
      }
      fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: body,
        keepalive: true
      }).catch(function () {});
    }

    function report() {
      var total = Math.round(totalWatched() * 10) / 10;
      if (total <= MIN_REPORT_SECONDS || total <= lastSent) return;
      lastSent = total;
      send(JSON.stringify({ token: TOKEN, seconds: total }));
    }

    video.addEventListener('playing', function () {
      endscreen.hidden = true;
      startTimer();
    });
    video.addEventListener('seeked', function () {
      if (!video.paused && !video.ended) startTimer();
    });
    ['pause', 'seeking', 'waiting'].forEach(function (name) {
      video.addEventListener(name, stopTimer);
    });
    video.addEventListener('ended', function () {
    stopTimer();
    report();
    watched = 0;   // the next play-through counts as a new view
    lastSent = 0;
    endscreen.hidden = false;
    });

    window.addEventListener('pagehide', report);
    document.addEventListener('visibilitychange', function () {
      if (document.visibilityState === 'hidden') report();
    });
  })();
  </script>
</body>
</html>
"""
