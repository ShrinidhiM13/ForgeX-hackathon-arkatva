(function () {
  'use strict';

  // 1. Conservative Service Worker Registration (root scope '/')
  if ('serviceWorker' in navigator) {
    window.addEventListener('load', function () {
      try {
        navigator.serviceWorker
          .register('/sw.js', { scope: '/' })
          .then(function (registration) {
            if (registration && typeof registration.update === 'function') {
              registration.update().catch(function () {});
            }
          })
          .catch(function () {});
      } catch (e) {}
    });
  }

  // 2. Progressive Web App Installation UX (Landing Page)
  var installButtons = Array.prototype.slice.call(document.querySelectorAll('[data-pwa-install]'));
  if (!installButtons.length) {
    return;
  }

  var iosGuide = document.querySelector('[data-pwa-ios-guide]');
  var iosDismissBtn = document.querySelector('[data-pwa-ios-dismiss]');
  var deferredPrompt = null;
  var DISMISS_KEY = 'dl-pwa-ios-dismissed';
  var PROMPT_DISMISS_SESSION_KEY = 'dl-pwa-prompt-dismissed';

  function isStandalone() {
    try {
      if (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches) {
        return true;
      }
      if (window.navigator && window.navigator.standalone === true) {
        return true;
      }
      if (document.referrer && document.referrer.indexOf('android-app://') === 0) {
        return true;
      }
    } catch (e) {}
    return false;
  }

  function isIosSafari() {
    try {
      var ua = window.navigator.userAgent || '';
      var isIos = /iPad|iPhone|iPod/.test(ua) || (window.navigator.platform === 'MacIntel' && window.navigator.maxTouchPoints > 1);
      var isSafari = /Safari/.test(ua) && !/CriOS|FxiOS|EdgiOS|OPiOS|DuckDuckGo/.test(ua);
      return isIos && isSafari;
    } catch (e) {
      return false;
    }
  }

  function setInstallVisible(visible) {
    installButtons.forEach(function (btn) {
      if (visible) {
        btn.classList.remove('hidden');
      } else {
        btn.classList.add('hidden');
      }
    });
  }

  function hideAllInstallUi() {
    setInstallVisible(false);
    if (iosGuide) {
      iosGuide.classList.add('hidden');
    }
  }

  if (isStandalone()) {
    hideAllInstallUi();
    return;
  }

  var sessionDismissed = false;
  try {
    sessionDismissed = sessionStorage.getItem(PROMPT_DISMISS_SESSION_KEY) === '1';
  } catch (e) {}

  window.addEventListener('beforeinstallprompt', function (event) {
    event.preventDefault();
    if (isStandalone() || sessionDismissed) {
      return;
    }
    deferredPrompt = event;
    setInstallVisible(true);
  });

  window.addEventListener('appinstalled', function () {
    deferredPrompt = null;
    hideAllInstallUi();
  });

  if (window.matchMedia) {
    var mql = window.matchMedia('(display-mode: standalone)');
    if (mql && typeof mql.addEventListener === 'function') {
      mql.addEventListener('change', function (evt) {
        if (evt.matches) {
          hideAllInstallUi();
        }
      });
    }
  }

  // iOS Safari does not emit beforeinstallprompt; offer subtle guidance when not dismissed
  var iosDismissed = false;
  try {
    iosDismissed = localStorage.getItem(DISMISS_KEY) === '1';
  } catch (e) {}

  if (!deferredPrompt && isIosSafari() && !iosDismissed) {
    setInstallVisible(true);
  }

  installButtons.forEach(function (btn) {
    btn.addEventListener('click', function () {
      if (deferredPrompt) {
        var promptEvent = deferredPrompt;
        deferredPrompt = null;
        try {
          promptEvent.prompt();
          if (promptEvent.userChoice && typeof promptEvent.userChoice.then === 'function') {
            promptEvent.userChoice
              .then(function (choice) {
                if (choice && choice.outcome === 'accepted') {
                  hideAllInstallUi();
                } else {
                  try {
                    sessionStorage.setItem(PROMPT_DISMISS_SESSION_KEY, '1');
                  } catch (e) {}
                  setInstallVisible(false);
                }
              })
              .catch(function () {
                setInstallVisible(false);
              });
          }
        } catch (e) {
          setInstallVisible(false);
        }
        return;
      }

      if (isIosSafari() && iosGuide) {
        var isHidden = iosGuide.classList.contains('hidden');
        iosGuide.classList.toggle('hidden', !isHidden);
        btn.setAttribute('aria-expanded', isHidden ? 'true' : 'false');
      }
    });
  });

  if (iosDismissBtn && iosGuide) {
    iosDismissBtn.addEventListener('click', function () {
      iosGuide.classList.add('hidden');
      try {
        localStorage.setItem(DISMISS_KEY, '1');
      } catch (e) {}
      setInstallVisible(false);
    });
  }
})();
