/**
 * Shared frontend bootstrap for Medical PACS pages.
 *
 * Contains the small, framework-free helpers the dashboards and both DWV viewers use:
 * safe DOM/tool guards, real DWV slice stepping (v0.33 removed the legacy slice API),
 * zoom/reset wrappers, and throttled touch/wheel navigation.
 */
(function (global) {
  'use strict';

  function safeInit(fn) {
    if (typeof fn !== 'function') return;
    var run = function () {
      try {
        fn();
      } catch (err) {
        console.error('Safe init error:', err);
      }
    };
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', run, { once: true });
    } else {
      run();
    }
  }

  function safeGetElement(id) {
    if (!id) return null;
    return document.getElementById(id) || null;
  }

  function safeSetSelectedTool(target, toolName) {
    // Guard: never call setSelectedTool on a null/undefined controller/app.
    if (!target || !toolName) return false;
    try {
      if (typeof target.setSelectedTool === 'function') {
        target.setSelectedTool(toolName);
        return true;
      }
      if (typeof target.setTool === 'function') {
        target.setTool(toolName);
        return true;
      }
      if (typeof target.getToolboxController === 'function') {
        var ctrl = target.getToolboxController();
        if (ctrl && typeof ctrl.setSelectedTool === 'function') {
          ctrl.setSelectedTool(toolName);
          return true;
        }
      }
    } catch (err) {
      console.warn('safeSetSelectedTool failed:', err);
    }
    return false;
  }

  // --- DWV navigation helpers -----------------------------------------------------

  /** The active layer group of a DWV App, or null. */
  function getActiveLayerGroup(app) {
    if (!app || typeof app.getActiveLayerGroup !== 'function') return null;
    try {
      return app.getActiveLayerGroup() || null;
    } catch (err) {
      return null;
    }
  }

  /** The active view layer of a DWV App, or null. */
  function getActiveViewLayer(app) {
    var group = getActiveLayerGroup(app);
    if (!group || typeof group.getActiveViewLayer !== 'function') return null;
    try {
      return group.getActiveViewLayer() || null;
    } catch (err) {
      return null;
    }
  }

  /** The view controller that owns slice scrolling and window/level. */
  function getActiveViewController(app) {
    var layer = getActiveViewLayer(app);
    if (!layer || typeof layer.getViewController !== 'function') return null;
    try {
      return layer.getViewController() || null;
    } catch (err) {
      return null;
    }
  }

  /**
   * Step one slice in `direction` (+1 forward, -1 back).
   *
   * DWV 0.33 removed the legacy `incrementSlice` API; the real entry point is the
   * active view controller's scroll index.
   */
  function stepSlice(app, direction) {
    var vc = getActiveViewController(app);
    if (!vc) return false;
    try {
      if (direction > 0 && typeof vc.incrementScrollIndex === 'function') {
        vc.incrementScrollIndex();
        return true;
      }
      if (direction < 0 && typeof vc.decrementScrollIndex === 'function') {
        vc.decrementScrollIndex();
        return true;
      }
    } catch (err) {
      console.warn('Slice step unavailable:', err);
    }
    return false;
  }

  /**
   * Convert a display-space point to the plane centre DWV's `zoom` expects.
   * Defaults to the centre of the visible view when no point is supplied.
   */
  function resolveZoomCenter(app, cx, cy) {
    var layer = getActiveViewLayer(app);
    var vc = getActiveViewController(app);
    var x = typeof cx === 'number' ? cx : null;
    var y = typeof cy === 'number' ? cy : null;

    try {
      if (x === null || y === null) {
        var divId = layer && typeof layer.getDivId === 'function' ? layer.getDivId() : null;
        var div = divId ? document.getElementById(divId) : null;
        if (div && div.clientWidth && div.clientHeight) {
          if (x === null) x = div.clientWidth / 2;
          if (y === null) y = div.clientHeight / 2;
        } else if (layer && typeof layer.getBaseSize === 'function') {
          var size = layer.getBaseSize();
          if (size) {
            if (x === null) x = size.x / 2;
            if (y === null) y = size.y / 2;
          }
        }
      }
    } catch (sizeError) { /* fall through to a plain point */ }

    if (x === null) x = 0;
    if (y === null) y = 0;

    var Point2D = global.dwv && global.dwv.Point2D;
    try {
      if (layer && vc && Point2D &&
          typeof layer.displayToMainPlanePos === 'function' &&
          typeof vc.getPlanePositionFromPlanePoint === 'function') {
        var planePos = layer.displayToMainPlanePos(new Point2D(x, y));
        var center = vc.getPlanePositionFromPlanePoint(planePos);
        if (center) {
          return {
            x: typeof center.getX === 'function' ? center.getX() : center.x,
            y: typeof center.getY === 'function' ? center.getY() : center.y
          };
        }
      }
    } catch (centerError) {
      console.warn('Zoom center conversion failed:', centerError);
    }
    return { x: x, y: y };
  }

  /** Zoom the active view by `step` (e.g. 0.15 or -0.15). */
  function zoomViewer(app, step, cx, cy) {
    if (!app || typeof app.zoom !== 'function' || !step) return false;
    try {
      var center = resolveZoomCenter(app, cx, cy);
      app.zoom(step, center.x, center.y);
      return true;
    } catch (err) {
      console.warn('Zoom unavailable:', err);
      return false;
    }
  }

  /** Pan the active view by a display-space delta. */
  function translateViewer(app, tx, ty) {
    if (!app || typeof app.translate !== 'function') return false;
    try {
      app.translate(tx || 0, ty || 0);
      return true;
    } catch (err) {
      console.warn('Pan unavailable:', err);
      return false;
    }
  }

  /** Reset zoom, pan and window/level for the active view. */
  function resetViewer(app) {
    if (!app) return false;
    try {
      if (typeof app.resetDisplay === 'function') {
        app.resetDisplay();
        return true;
      }
      if (typeof app.resetZoom === 'function') {
        app.resetZoom();
        return true;
      }
      if (typeof app.reset === 'function') {
        app.reset();
        return true;
      }
    } catch (err) {
      console.warn('Reset unavailable:', err);
    }
    return false;
  }

  // --- touch / wheel navigation ---------------------------------------------------

  function now() {
    return Date.now ? Date.now() : new Date().getTime();
  }

  /**
   * Throttled slice-step dispatcher for touch devices.
   *
   * DWV's native touch handler steps every 15px, which skips many slices per swipe.
   * This controller paces steps to one per `intervalMs` and requires `minSwipePx` of
   * travel. Axis may be fixed (`x`/`y`) or `auto` to follow the dominant direction.
   */
  function createTouchThrottle(options) {
    var opts = options || {};
    var intervalMs = typeof opts.intervalMs === 'number' ? opts.intervalMs : 180;
    var minSwipePx = typeof opts.minSwipePx === 'number' ? opts.minSwipePx : 32;
    var axis = (opts.axis === 'x' || opts.axis === 'y') ? opts.axis : 'auto';

    var lastStepTime = 0;
    var startX = 0, startY = 0, lastX = 0, lastY = 0;
    var accumulatedX = 0, accumulatedY = 0;
    var tracking = false;
    var resolvedAxis = axis === 'auto' ? null : axis;

    return {
      /** Begin tracking a gesture. */
      start: function (event) {
        var touch = event && event.touches ? event.touches[0] : null;
        if (!touch) return false;
        startX = lastX = touch.clientX;
        startY = lastY = touch.clientY;
        accumulatedX = 0;
        accumulatedY = 0;
        resolvedAxis = axis === 'auto' ? null : axis;
        tracking = true;
        return true;
      },
      /**
       * Feed a move event; returns +1 / -1 when a slice step should fire, 0 otherwise.
       */
      move: function (event) {
        if (!tracking) return 0;
        var touch = event && event.touches ? event.touches[0] : null;
        if (!touch) return 0;

        var dx = touch.clientX - lastX;
        var dy = touch.clientY - lastY;
        lastX = touch.clientX;
        lastY = touch.clientY;
        accumulatedX += dx;
        accumulatedY += dy;

        if (!resolvedAxis) {
          // Wait until the gesture is clearly along one axis, so diagonal jitter
          // does not produce sideways steps.
          var absX = Math.abs(accumulatedX);
          var absY = Math.abs(accumulatedY);
          if (Math.max(absX, absY) < minSwipePx) return 0;
          resolvedAxis = absX >= absY ? 'x' : 'y';
        }

        var magnitude = resolvedAxis === 'x' ? accumulatedX : accumulatedY;
        if (Math.abs(magnitude) < minSwipePx) return 0;

        var stamp = now();
        if (stamp - lastStepTime < intervalMs) return 0;

        lastStepTime = stamp;
        var direction = magnitude > 0 ? 1 : -1;
        accumulatedX = 0;
        accumulatedY = 0;
        return direction;
      },
      /** End tracking (touchend/cancel). */
      end: function () {
        tracking = false;
        accumulatedX = 0;
        accumulatedY = 0;
        return 0;
      },
      reset: function () {
        tracking = false;
        accumulatedX = 0;
        accumulatedY = 0;
        lastStepTime = 0;
      },
      isTracking: function () {
        return tracking;
      }
    };
  }

  /**
   * Attach throttled touch slice navigation to a viewer container.
   *
   * Listeners run in the capture phase and stop the event when the gesture is ours.
   * That pre-empts DWV's own Scroll touch handler (which would otherwise step a second
   * time), while `shouldHandle` keeps WindowLevel/ZoomAndPan gestures untouched.
   */
  function attachThrottledSliceNavigation(container, stepFn, options) {
    if (!container || typeof stepFn !== 'function') return null;
    var opts = options || {};
    var throttle = createTouchThrottle(opts);
    var shouldHandle = typeof opts.shouldHandle === 'function' ? opts.shouldHandle : null;
    var touchId = null;

    function onTouchStart(event) {
      if (event.touches && event.touches.length > 1) {
        throttle.reset();
        touchId = null;
        return;
      }
      if (shouldHandle && !shouldHandle(event)) {
        throttle.reset();
        touchId = null;
        return;
      }
      touchId = event.touches && event.touches[0] ? event.touches[0].identifier : null;
      throttle.start(event);
      // Own the gesture from the start so DWV's Scroll tool does not initialise a
      // second, unthrottled slice drag underneath us.
      event.stopPropagation();
    }

    function onTouchMove(event) {
      if (!throttle.isTracking()) return;
      if (touchId !== null && event.touches) {
        var found = null;
        for (var i = 0; i < event.touches.length; i++) {
          if (event.touches[i].identifier === touchId) { found = event.touches[i]; break; }
        }
        if (!found) return; // original finger lifted; ignore replacement touches
      }
      // This is an owned slice gesture: keep DWV and the page from also reacting.
      event.stopPropagation();
      if (event.cancelable) event.preventDefault();
      var dir = throttle.move(event);
      if (dir !== 0) {
        try { stepFn(dir); } catch (err) { console.warn('slice step failed:', err); }
      }
    }

    function onTouchEnd() {
      touchId = null;
      throttle.end();
    }

    var listenerOptions = { capture: true, passive: false };
    container.addEventListener('touchstart', onTouchStart, listenerOptions);
    container.addEventListener('touchmove', onTouchMove, listenerOptions);
    container.addEventListener('touchend', onTouchEnd, listenerOptions);
    container.addEventListener('touchcancel', onTouchEnd, listenerOptions);

    return {
      destroy: function () {
        container.removeEventListener('touchstart', onTouchStart, listenerOptions);
        container.removeEventListener('touchmove', onTouchMove, listenerOptions);
        container.removeEventListener('touchend', onTouchEnd, listenerOptions);
        container.removeEventListener('touchcancel', onTouchEnd, listenerOptions);
      }
    };
  }

  /**
   * Attach throttled wheel slice navigation. Capture phase + stopPropagation keeps
   * DWV's own wheel handler from also stepping.
   */
  function attachWheelNavigation(container, stepFn, options) {
    if (!container || typeof stepFn !== 'function') return null;
    var opts = options || {};
    var intervalMs = typeof opts.intervalMs === 'number' ? opts.intervalMs : 120;
    var shouldHandle = typeof opts.shouldHandle === 'function' ? opts.shouldHandle : null;
    var lastStep = 0;

    function onWheel(event) {
      if (shouldHandle && !shouldHandle(event)) return;
      event.preventDefault();
      event.stopPropagation();
      var stamp = now();
      if (stamp - lastStep < intervalMs) return;
      lastStep = stamp;
      var delta = typeof event.deltaY === 'number' ? event.deltaY : -event.wheelDelta;
      if (!delta) return;
      try { stepFn(delta > 0 ? 1 : -1); } catch (err) { console.warn('wheel step failed:', err); }
    }

    var listenerOptions = { capture: true, passive: false };
    container.addEventListener('wheel', onWheel, listenerOptions);

    return {
      destroy: function () {
        container.removeEventListener('wheel', onWheel, listenerOptions);
      }
    };
  }

  global.MedicalPacsApp = global.MedicalPacsApp || {};
  global.MedicalPacsApp.safeInit = safeInit;
  global.MedicalPacsApp.safeGetElement = safeGetElement;
  global.MedicalPacsApp.safeSetSelectedTool = safeSetSelectedTool;
  global.MedicalPacsApp.getActiveLayerGroup = getActiveLayerGroup;
  global.MedicalPacsApp.getActiveViewLayer = getActiveViewLayer;
  global.MedicalPacsApp.getActiveViewController = getActiveViewController;
  global.MedicalPacsApp.stepSlice = stepSlice;
  global.MedicalPacsApp.zoomViewer = zoomViewer;
  global.MedicalPacsApp.translateViewer = translateViewer;
  global.MedicalPacsApp.resetViewer = resetViewer;
  global.MedicalPacsApp.createTouchThrottle = createTouchThrottle;
  global.MedicalPacsApp.attachThrottledSliceNavigation = attachThrottledSliceNavigation;
  global.MedicalPacsApp.attachWheelNavigation = attachWheelNavigation;
})(window);
