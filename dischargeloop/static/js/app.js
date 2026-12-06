document.addEventListener('DOMContentLoaded', () => {
  // Enable width transitions only after initial layout settles
  requestAnimationFrame(() => {
    document.documentElement.dataset.sidebarReady = 'true';
  });

  // Theme toggle persistence (light/dark)
  document.querySelectorAll('[data-theme-toggle]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const isDark = document.documentElement.classList.toggle('dark');
      try {
        localStorage.setItem('dl-theme', isDark ? 'dark' : 'light');
      } catch (e) {}
    });
  });

  // Landing page mobile navigation toggle
  const landingMenuBtn = document.getElementById('dl-mobile-menu-btn');
  const landingMobileNav = document.getElementById('dl-mobile-nav');
  if (landingMenuBtn && landingMobileNav) {
    landingMenuBtn.addEventListener('click', () => {
      const hidden = landingMobileNav.classList.toggle('hidden');
      landingMenuBtn.setAttribute('aria-expanded', hidden ? 'false' : 'true');
    });
  }

  // Sidebar collapse, mobile drawer, focus management, and collapsed tooltips
  const sidebar = document.getElementById('app-sidebar');
  const collapseBtn = document.getElementById('sidebar-collapse-btn');
  const mobileOpenBtn = document.getElementById('mobile-sidebar-open');
  const mobileCloseBtn = document.getElementById('mobile-sidebar-close');
  const backdrop = document.getElementById('sidebar-backdrop');
  const tooltipEl = document.getElementById('sidebar-tooltip');
  let activeTooltipTrigger = null;

  function isMobileViewport() {
    return window.innerWidth < 768;
  }

  function isTabletViewport() {
    return window.innerWidth >= 768 && window.innerWidth < 1024;
  }

  function storageKeyForViewport() {
    return isTabletViewport() ? 'dl_sidebar_tablet_collapsed' : 'dl_sidebar_collapsed';
  }

  function hideTooltip() {
    if (!tooltipEl) return;
    tooltipEl.classList.remove('opacity-100');
    tooltipEl.classList.add('opacity-0');
    if (activeTooltipTrigger) {
      activeTooltipTrigger.removeAttribute('aria-describedby');
      activeTooltipTrigger = null;
    }
  }

  function showTooltip(trigger) {
    if (!tooltipEl || isMobileViewport()) return;
    if (document.documentElement.dataset.sidebarCollapsed !== 'true') return;
    const text = trigger.getAttribute('data-sb-tooltip');
    if (!text) return;

    if (activeTooltipTrigger && activeTooltipTrigger !== trigger) {
      activeTooltipTrigger.removeAttribute('aria-describedby');
    }
    activeTooltipTrigger = trigger;
    tooltipEl.textContent = text;
    trigger.setAttribute('aria-describedby', 'sidebar-tooltip');

    const rect = trigger.getBoundingClientRect();
    const sidebarRect = sidebar ? sidebar.getBoundingClientRect() : rect;
    const left = Math.round(Math.max(rect.right, sidebarRect.right) + 10);
    const top = Math.round(Math.max(16, Math.min(window.innerHeight - 24, rect.top + rect.height / 2)));

    tooltipEl.style.left = left + 'px';
    tooltipEl.style.top = top + 'px';
    tooltipEl.style.transform = 'translateY(-50%)';
    tooltipEl.classList.remove('opacity-0');
    tooltipEl.classList.add('opacity-100');
  }

  function syncCollapseButton() {
    if (!collapseBtn) return;
    const collapsed = document.documentElement.dataset.sidebarCollapsed === 'true';
    const label = collapsed ? 'Expand sidebar' : 'Collapse sidebar';
    collapseBtn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    collapseBtn.setAttribute('aria-label', label);
    collapseBtn.setAttribute('title', label);
    collapseBtn.setAttribute('data-sb-tooltip', label);
    if (!collapsed) {
      hideTooltip();
    }
  }

  function applyStoredResponsiveState() {
    if (isMobileViewport()) return;
    try {
      const stored = localStorage.getItem(storageKeyForViewport());
      const collapsed = stored === null ? isTabletViewport() : stored === 'true';
      document.documentElement.dataset.sidebarCollapsed = collapsed ? 'true' : 'false';
    } catch (e) {
      document.documentElement.dataset.sidebarCollapsed = isTabletViewport() ? 'true' : 'false';
    }
    syncCollapseButton();
  }

  function openMobileDrawer() {
    if (!sidebar || !backdrop) return;
    sidebar.setAttribute('data-mobile-open', 'true');
    sidebar.setAttribute('aria-modal', 'true');
    sidebar.setAttribute('role', 'dialog');
    backdrop.classList.remove('opacity-0', 'pointer-events-none');
    backdrop.classList.add('opacity-100', 'pointer-events-auto');
    if (mobileOpenBtn) mobileOpenBtn.setAttribute('aria-expanded', 'true');
    document.body.classList.add('overflow-hidden');
    if (mobileCloseBtn) {
      mobileCloseBtn.focus();
    }
  }

  function closeMobileDrawer(restoreFocus = true) {
    if (!sidebar || !backdrop) return;
    const wasOpen = sidebar.getAttribute('data-mobile-open') === 'true';
    sidebar.setAttribute('data-mobile-open', 'false');
    sidebar.removeAttribute('aria-modal');
    sidebar.removeAttribute('role');
    backdrop.classList.remove('opacity-100', 'pointer-events-auto');
    backdrop.classList.add('opacity-0', 'pointer-events-none');
    if (mobileOpenBtn) mobileOpenBtn.setAttribute('aria-expanded', 'false');
    document.body.classList.remove('overflow-hidden');
    if (wasOpen && restoreFocus && mobileOpenBtn && isMobileViewport()) {
      mobileOpenBtn.focus();
    }
  }

  if (sidebar) {
    syncCollapseButton();

    if (collapseBtn) {
      collapseBtn.addEventListener('click', () => {
        const nextCollapsed = document.documentElement.dataset.sidebarCollapsed !== 'true';
        document.documentElement.dataset.sidebarCollapsed = nextCollapsed ? 'true' : 'false';
        try {
          localStorage.setItem(storageKeyForViewport(), nextCollapsed ? 'true' : 'false');
        } catch (e) {}
        syncCollapseButton();
      });
    }

    if (mobileOpenBtn) {
      mobileOpenBtn.addEventListener('click', openMobileDrawer);
    }
    if (mobileCloseBtn) {
      mobileCloseBtn.addEventListener('click', () => closeMobileDrawer(true));
    }
    if (backdrop) {
      backdrop.addEventListener('click', () => closeMobileDrawer(true));
    }

    sidebar.querySelectorAll('[data-nav-link="true"]').forEach((link) => {
      link.addEventListener('click', () => {
        if (isMobileViewport()) {
          closeMobileDrawer(false);
        }
      });
    });

    sidebar.querySelectorAll('[data-sb-tooltip]').forEach((el) => {
      el.addEventListener('mouseenter', () => showTooltip(el));
      el.addEventListener('mouseleave', hideTooltip);
      el.addEventListener('focusin', () => showTooltip(el));
      el.addEventListener('focusout', hideTooltip);
    });

    const navScrollEl = sidebar.querySelector('nav');
    if (navScrollEl) {
      navScrollEl.addEventListener('scroll', hideTooltip, { passive: true });
    }

    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') {
        hideTooltip();
        if (isMobileViewport() && sidebar.getAttribute('data-mobile-open') === 'true') {
          closeMobileDrawer(true);
        }
        return;
      }

      if (event.key === 'Tab' && isMobileViewport() && sidebar.getAttribute('data-mobile-open') === 'true') {
        const focusable = Array.from(
          sidebar.querySelectorAll('a[href], button:not([disabled]), [tabindex]:not([tabindex="-1"])')
        ).filter((node) => node.offsetParent !== null);
        if (!focusable.length) return;
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      }
    });

    let lastBreakpoint = isMobileViewport() ? 'mobile' : (isTabletViewport() ? 'tablet' : 'desktop');
    window.addEventListener('resize', () => {
      hideTooltip();
      const currentBreakpoint = isMobileViewport() ? 'mobile' : (isTabletViewport() ? 'tablet' : 'desktop');
      if (!isMobileViewport() && sidebar.getAttribute('data-mobile-open') === 'true') {
        closeMobileDrawer(false);
      }
      if (currentBreakpoint !== lastBreakpoint) {
        lastBreakpoint = currentBreakpoint;
        applyStoredResponsiveState();
      }
    });
  }

  // Reusable Slide-Over Drawers & Centered Modals
  let activeOverlay = null;
  let lastOverlayTrigger = null;

  function openOverlay(overlay, trigger) {
    if (!overlay) return;
    if (activeOverlay && activeOverlay !== overlay) {
      closeOverlay(activeOverlay, false);
    }
    activeOverlay = overlay;
    lastOverlayTrigger = trigger || document.activeElement;
    overlay.classList.remove('hidden');
    overlay.setAttribute('data-open', 'true');
    document.body.classList.add('overflow-hidden');

    const backdropEl = overlay.querySelector('[data-drawer-backdrop]');
    const panelEl = overlay.querySelector('[data-drawer-panel]');
    const kind = overlay.getAttribute('data-overlay-container');
    requestAnimationFrame(() => {
      if (backdropEl) {
        backdropEl.classList.remove('opacity-0');
        backdropEl.classList.add('opacity-100');
      }
      if (panelEl) {
        if (kind === 'drawer') {
          panelEl.classList.remove('translate-x-full');
          panelEl.classList.add('translate-x-0');
        } else {
          panelEl.classList.remove('scale-95', 'opacity-0');
          panelEl.classList.add('scale-100', 'opacity-100');
        }
      }
    });

    const firstField = overlay.querySelector(
      'input:not([type="hidden"]):not([disabled]), select:not([disabled]), textarea:not([disabled]), button[data-close-drawer]'
    );
    if (firstField) {
      setTimeout(() => firstField.focus(), 60);
    }
  }

  function closeOverlay(overlay, restoreFocus = true) {
    if (!overlay) return;
    const backdropEl = overlay.querySelector('[data-drawer-backdrop]');
    const panelEl = overlay.querySelector('[data-drawer-panel]');
    const kind = overlay.getAttribute('data-overlay-container');

    overlay.setAttribute('data-open', 'false');
    if (backdropEl) {
      backdropEl.classList.remove('opacity-100');
      backdropEl.classList.add('opacity-0');
    }
    if (panelEl) {
      if (kind === 'drawer') {
        panelEl.classList.remove('translate-x-0');
        panelEl.classList.add('translate-x-full');
      } else {
        panelEl.classList.remove('scale-100', 'opacity-100');
        panelEl.classList.add('scale-95', 'opacity-0');
      }
    }
    setTimeout(() => {
      if (overlay.getAttribute('data-open') === 'false') {
        overlay.classList.add('hidden');
      }
    }, 200);

    if (activeOverlay === overlay) {
      activeOverlay = null;
      document.body.classList.remove('overflow-hidden');
    }
    if (restoreFocus && lastOverlayTrigger && typeof lastOverlayTrigger.focus === 'function') {
      lastOverlayTrigger.focus();
      lastOverlayTrigger = null;
    }
  }

  document.querySelectorAll('[data-open-drawer]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const targetId = btn.getAttribute('data-open-drawer');
      const overlay = document.getElementById(targetId);
      if (!overlay) return;

      if (btn.dataset.formAction) {
        const form = overlay.querySelector('form[data-dynamic-form]');
        if (form) form.setAttribute('action', btn.dataset.formAction);
      }
      if (btn.dataset.contextLabel) {
        const labelEl = overlay.querySelector('[data-dynamic-context]');
        if (labelEl) labelEl.textContent = btn.dataset.contextLabel;
      }
      if (btn.dataset.selectNurse !== undefined) {
        const nurseSelect = overlay.querySelector('select[name="assigned_nurse_id"]');
        if (nurseSelect) nurseSelect.value = btn.dataset.selectNurse || '';
      }
      if (btn.dataset.resolutionNotes !== undefined) {
        const notesInput = overlay.querySelector('[name="resolution_notes"]');
        if (notesInput) notesInput.value = btn.dataset.resolutionNotes || '';
      }
      const callFieldMap = {
        callScheduled: '[name="scheduled_for"]',
        callPhone: '[name="to_number"]',
        callRecipient: '[name="recipient_type"]',
        callPurpose: '[name="call_purpose"]',
        callRetries: '[name="max_retries"]',
        callScript: '[name="ai_script"]',
      };
      Object.keys(callFieldMap).forEach((dataKey) => {
        if (btn.dataset[dataKey] !== undefined) {
          const el = overlay.querySelector(callFieldMap[dataKey]);
          if (el) el.value = btn.dataset[dataKey] || '';
        }
      });
      openOverlay(overlay, btn);
    });
  });

  document.querySelectorAll('[data-overlay-container]').forEach((overlay) => {
    const backdropEl = overlay.querySelector('[data-drawer-backdrop]');
    if (backdropEl) {
      backdropEl.addEventListener('click', () => closeOverlay(overlay, true));
    }
    overlay.querySelectorAll('[data-close-drawer]').forEach((closeBtn) => {
      closeBtn.addEventListener('click', () => closeOverlay(overlay, true));
    });
  });

  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && activeOverlay) {
      closeOverlay(activeOverlay, true);
    }
  });

  // Live Search & Status Filter Toolbars
  document.querySelectorAll('[data-filter-toolbar]').forEach((toolbar) => {
    const targetId = toolbar.getAttribute('data-filter-toolbar');
    const container = document.getElementById(targetId);
    if (!container) return;

    const searchInput = toolbar.querySelector('[data-filter-search]');
    const pills = Array.from(toolbar.querySelectorAll('[data-filter-pill]'));
    const countEl = toolbar.querySelector(`[data-filter-count="${targetId}"]`);
    const emptyNotice = document.querySelector(`[data-filter-empty="${targetId}"]`);
    let activeStatus = 'all';

    function applyFilters() {
      const query = (searchInput ? searchInput.value : '').trim().toLowerCase();
      const items = Array.from(container.querySelectorAll('[data-filter-item]'));
      let visibleCount = 0;

      items.forEach((item) => {
        const haystack = (item.getAttribute('data-search-text') || item.textContent || '').toLowerCase();
        const statusList = (item.getAttribute('data-status') || '').toLowerCase().split(',').map((s) => s.trim());
        const matchesQuery = !query || haystack.includes(query);
        const matchesStatus = activeStatus === 'all' || statusList.includes(activeStatus);
        const show = matchesQuery && matchesStatus;
        item.classList.toggle('hidden', !show);
        if (show) visibleCount += 1;
      });

      if (countEl) {
        countEl.textContent = `${visibleCount} ${visibleCount === 1 ? 'record' : 'records'}`;
      }
      if (emptyNotice) {
        emptyNotice.classList.toggle('hidden', !(items.length > 0 && visibleCount === 0));
      }
    }

    if (searchInput) {
      searchInput.addEventListener('input', applyFilters);
    }
    pills.forEach((pill) => {
      pill.addEventListener('click', () => {
        activeStatus = (pill.getAttribute('data-filter-pill') || 'all').toLowerCase();
        pills.forEach((other) => {
          const isSelected = other === pill;
          other.setAttribute('aria-pressed', isSelected ? 'true' : 'false');
          other.classList.toggle('bg-teal-50', isSelected);
          other.classList.toggle('text-teal-800', isSelected);
          other.classList.toggle('border-teal-200', isSelected);
          other.classList.toggle('bg-white', !isSelected);
          other.classList.toggle('text-slate-600', !isSelected);
          other.classList.toggle('border-slate-200', !isSelected);
        });
        applyFilters();
      });
    });
  });

  // Horizontal Tabbed Navigation
  document.querySelectorAll('[data-tabs-root]').forEach((root) => {
    const tabButtons = Array.from(root.querySelectorAll('[data-tab-target]'));
    const tabPanels = Array.from(root.querySelectorAll('[data-tab-panel]'));
    if (!tabButtons.length || !tabPanels.length) return;

    function activateTab(targetName, updateHash = false) {
      tabButtons.forEach((btn) => {
        const isActive = btn.getAttribute('data-tab-target') === targetName;
        btn.setAttribute('aria-selected', isActive ? 'true' : 'false');
        btn.classList.toggle('border-teal-600', isActive);
        btn.classList.toggle('text-teal-700', isActive);
        btn.classList.toggle('font-semibold', isActive);
        btn.classList.toggle('border-transparent', !isActive);
        btn.classList.toggle('text-slate-600', !isActive);
      });
      tabPanels.forEach((panel) => {
        const isMatch = panel.getAttribute('data-tab-panel') === targetName;
        panel.classList.toggle('hidden', !isMatch);
      });
      if (updateHash && window.history && window.history.replaceState) {
        window.history.replaceState(null, '', '#tab=' + encodeURIComponent(targetName));
      }
    }

    tabButtons.forEach((btn) => {
      btn.addEventListener('click', () => {
        activateTab(btn.getAttribute('data-tab-target'), true);
      });
    });

    root.querySelectorAll('[data-switch-tab]').forEach((trigger) => {
      trigger.addEventListener('click', () => {
        activateTab(trigger.getAttribute('data-switch-tab'), true);
      });
    });

    const hashMatch = window.location.hash.match(/^#tab=([a-zA-Z0-9_-]+)$/);
    if (hashMatch && tabPanels.some((p) => p.getAttribute('data-tab-panel') === hashMatch[1])) {
      activateTab(hashMatch[1], false);
    }
  });

  // Global calm "Please wait..." UX on POST form submissions
  const banner = document.getElementById('dl-wait-banner');
  const bannerText = document.getElementById('dl-wait-text');
  document.querySelectorAll('form[method="post" i]').forEach((form) => {
    let clickedBtn = null;
    form.querySelectorAll('button, input[type="submit"]').forEach((btn) => {
      btn.addEventListener('click', () => {
        clickedBtn = btn;
      });
    });
    form.addEventListener('submit', () => {
      const msg =
        (clickedBtn && clickedBtn.dataset.waitMsg) ||
        form.dataset.waitMsg ||
        'Working on your request — verifying rules and updating records, please wait...';
      if (banner && bannerText) {
        bannerText.textContent = msg;
        banner.classList.remove('hidden');
      }
      form.querySelectorAll('button[type="submit"], button:not([type])').forEach((btn) => {
        setTimeout(() => {
          btn.disabled = true;
        }, 0);
        btn.classList.add('opacity-60', 'cursor-wait');
        if (btn.dataset.keepIcon === 'true') {
          return;
        }
        if (btn === clickedBtn || form.querySelectorAll('button').length === 1) {
          btn.textContent = btn.dataset.waitLabel || 'Please wait...';
        }
      });
    });
  });
});
