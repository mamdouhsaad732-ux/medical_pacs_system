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

  // --- geometry / slice sync helpers ---------------------------------------------

  function toNumberArray(value) {
    if (!value) return null;
    if (Array.isArray(value)) {
      var out = value.map(function (v) { return Number(v); });
      return out.every(function (v) { return Number.isFinite(v); }) ? out : null;
    }
    // pydicom MultiValue may serialize as array; handle array-like
    if (typeof value === 'object' && typeof value.length === 'number') {
      var out2 = [];
      for (var i = 0; i < value.length; i++) out2.push(Number(value[i]));
      return out2.every(function (v) { return Number.isFinite(v); }) ? out2 : null;
    }
    return null;
  }

  function dot3(a, b) {
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
  }

  function cross3(a, b) {
    return [
      a[1] * b[2] - a[2] * b[1],
      a[2] * b[0] - a[0] * b[2],
      a[0] * b[1] - a[1] * b[0]
    ];
  }

  function norm3(v) {
    var n = Math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2]);
    if (!n) return null;
    return [v[0] / n, v[1] / n, v[2] / n];
  }

  function sub3(a, b) { return [a[0] - b[0], a[1] - b[1], a[2] - b[2]]; }
  function add3(a, b) { return [a[0] + b[0], a[1] + b[1], a[2] + b[2]]; }
  function scale3(a, s) { return [a[0] * s, a[1] * s, a[2] * s]; }

  function getSliceNormal(sliceMeta) {
    var iop = toNumberArray(sliceMeta && sliceMeta.imageOrientationPatient);
    if (!iop || iop.length !== 6) return null;
    var row = [iop[0], iop[1], iop[2]];
    var col = [iop[3], iop[4], iop[5]];
    return norm3(cross3(row, col));
  }

  function getSlicePosition(sliceMeta) {
    var ipp = toNumberArray(sliceMeta && sliceMeta.imagePositionPatient);
    if (!ipp || ipp.length !== 3) return null;
    return ipp;
  }

  function getSliceRowCol(sliceMeta) {
    var iop = toNumberArray(sliceMeta && sliceMeta.imageOrientationPatient);
    if (!iop || iop.length !== 6) return null;
    return { row: [iop[0], iop[1], iop[2]], col: [iop[3], iop[4], iop[5]] };
  }

  /** Projection of a slice's IPP onto a normal axis. */
  function sliceProjection(sliceMeta, normal) {
    var ipp = getSlicePosition(sliceMeta);
    if (!ipp || !normal) return null;
    return dot3(ipp, normal);
  }

  /** Find nearest slice index in targetSlices to sourceSlice's plane (along source normal). */
  function findNearestSliceIndex(sourceSlice, targetSlices) {
    if (!sourceSlice || !Array.isArray(targetSlices) || !targetSlices.length) return -1;
    var sourceNormal = getSliceNormal(sourceSlice);
    var sourcePos = sliceProjection(sourceSlice, sourceNormal);
    // Fallback: if source normal missing, try target normal
    if (sourcePos === null) {
      var tNormal = null;
      for (var k = 0; k < targetSlices.length && !tNormal; k++) tNormal = getSliceNormal(targetSlices[k]);
      sourceNormal = tNormal;
      sourcePos = sliceProjection(sourceSlice, sourceNormal);
    }
    if (sourcePos === null || !sourceNormal) return -1;

    var bestIdx = -1;
    var bestDist = Infinity;
    for (var i = 0; i < targetSlices.length; i++) {
      var p = sliceProjection(targetSlices[i], sourceNormal);
      if (p === null) continue;
      var d = Math.abs(p - sourcePos);
      if (d < bestDist) { bestDist = d; bestIdx = i; }
    }
    return bestIdx;
  }

  /**
   * Compute reference line segment (in target slice's pixel/index coords) representing
   * intersection of source slice plane with target slice plane.
   * Returns {x1,y1,x2,y2} in target image pixel coordinates, or null.
   */
  function computeReferenceLine(sourceSlice, targetSlice, targetRows, targetCols) {
    var sNormal = getSliceNormal(sourceSlice);
    var sPos = getSlicePosition(sourceSlice);
    var tPos = getSlicePosition(targetSlice);
    var tRC = getSliceRowCol(targetSlice);
    if (!sNormal || !sPos || !tPos || !tRC) return null;

    // Line direction in 3D = cross(targetNormal, sourceNormal)
    var tNormal = norm3(cross3(tRC.row, tRC.col));
    if (!tNormal) return null;
    var dir = cross3(tNormal, sNormal);
    var dirNorm = norm3(dir);
    if (!dirNorm) return null; // planes parallel

    // Solve for a point p on both planes:
    // (p - sPos).sNormal = 0, (p - tPos).tNormal = 0, p lies in target plane.
    // Work in target plane coordinates (u along row dir, v along col dir) with origin tPos.
    // p = tPos + u*row + v*col
    // (tPos + u*row + v*col - sPos).sNormal = 0 => u*(row.sNormal) + v*(col.sNormal) = (sPos - tPos).sNormal
    var rhs = dot3(sub3(sPos, tPos), sNormal);
    var a = dot3(tRC.row, sNormal);
    var b = dot3(tRC.col, sNormal);
    // Pick a point on the line
    var u0, v0;
    if (Math.abs(a) >= Math.abs(b) && Math.abs(a) > 1e-8) {
      u0 = rhs / a; v0 = 0;
    } else if (Math.abs(b) > 1e-8) {
      u0 = 0; v0 = rhs / b;
    } else {
      return null; // target plane parallel to source plane in a degenerate way
    }

    // Project 3D direction onto target row/col to get 2D direction in pixel space
    var du = dot3(dirNorm, tRC.row);
    var dv = dot3(dirNorm, tRC.col);
    // Normalize 2D direction for extension
    var d2len = Math.sqrt(du * du + dv * dv);
    if (d2len < 1e-8) return null;
    du /= d2len; dv /= d2len;

    // Convert (u,v) from mm to pixel indices using pixel spacing
    var ps = toNumberArray(targetSlice.pixelSpacing);
    var colSpacing = (ps && ps.length >= 2 && ps[1] > 0) ? ps[1] : 1; // PixelSpacing is [rowSpacing, colSpacing]
    var rowSpacing = (ps && ps.length >= 1 && ps[0] > 0) ? ps[0] : 1;
    // u is along row direction in mm => column pixel index delta = u / colSpacing? 
    // DICOM: ImageOrientationPatient row direction maps to columns increasing, col dir maps to rows increasing.
    // PixelSpacing = [row spacing (between rows, i.e. vertical), col spacing (between cols, i.e. horizontal)]
    var x0 = u0 / colSpacing;
    var y0 = v0 / rowSpacing;
    var dx = du / colSpacing;
    var dy = dv / rowSpacing;
    // renormalize direction in pixel space
    var plen = Math.sqrt(dx * dx + dy * dy);
    if (plen < 1e-8) return null;
    dx /= plen; dy /= plen;

    // Extend line to image bounds
    var maxDim = Math.max(Number(targetCols) || 512, Number(targetRows) || 512) * 4;
    return {
      x1: x0 - dx * maxDim,
      y1: y0 - dy * maxDim,
      x2: x0 + dx * maxDim,
      y2: y0 + dy * maxDim
    };
  }

  /** Get current scroll/slice index from a DWV app (best effort). */
  function getCurrentSliceIndex(app) {
    var vc = getActiveViewController(app);
    if (!vc) return null;
    try {
      if (typeof vc.getCurrentIndex === 'function') {
        var idx = vc.getCurrentIndex();
        var scrollDim = (typeof vc.getScrollIndex === 'function') ? vc.getScrollIndex() : (typeof vc.getScrollDimIndex === 'function' ? vc.getScrollDimIndex() : 2);
        if (idx && typeof idx.get === 'function') {
          var v = idx.get(scrollDim);
          if (typeof v === 'number' && Number.isFinite(v)) return v;
        }
        // Some versions return a plain object/array
        if (idx && typeof idx.lengths === 'function' && typeof idx.get === 'function') {
          var vv = idx.get(scrollDim);
          if (typeof vv === 'number' && Number.isFinite(vv)) return vv;
        }
      }
    } catch (err) { /* ignore */ }
    try {
      if (typeof vc.getCurrentScrollIndexValue === 'function') {
        var sv = vc.getCurrentScrollIndexValue();
        if (typeof sv === 'number' && Number.isFinite(sv)) return sv;
      }
    } catch (err2) { /* ignore */ }
    return null;
  }

  /** Set current slice index on a DWV app (best effort). */
  function setSliceIndex(app, targetIndex) {
    var vc = getActiveViewController(app);
    if (!vc || typeof targetIndex !== 'number') return false;
    targetIndex = Math.max(0, Math.round(targetIndex));
    try {
      if (typeof vc.getCurrentIndex === 'function' && typeof vc.setCurrentIndex === 'function') {
        var idx = vc.getCurrentIndex();
        var scrollDim = (typeof vc.getScrollIndex === 'function') ? vc.getScrollIndex() : (typeof vc.getScrollDimIndex === 'function' ? vc.getScrollDimIndex() : 2);
        if (idx && typeof idx.get === 'function') {
          var current = idx.get(scrollDim);
          if (current === targetIndex) return true;
          // clone index values
          var values = [];
          var len = typeof idx.length === 'function' ? idx.length() : (idx.lengths ? idx.lengths().length : 3);
          for (var i = 0; i < len; i++) values.push(idx.get(i));
          values[scrollDim] = targetIndex;
          // construct new Index
          var IndexCtor = (global.dwv && global.dwv.math && global.dwv.math.Index) ? global.dwv.math.Index : null;
          if (IndexCtor) {
            var newIdx = new IndexCtor(values);
            vc.setCurrentIndex(newIdx);
            return true;
          }
        }
      }
    } catch (err) {
      console.warn('setSliceIndex failed:', err);
    }
    // Fallback: step (best-effort). If current index is unreadable, assume 0
    // which is safe for freshly loaded panes (the alignment case) and avoids
    // leaving a loaded pane stuck at slice 0.
    try {
      var cur = getCurrentSliceIndex(app);
      if (typeof cur !== 'number' || !Number.isFinite(cur)) cur = 0;
      var guard = 0;
      while (cur < targetIndex && guard++ < 2000) { if (!stepSlice(app, 1)) break; cur++; }
      while (cur > targetIndex && guard++ < 4000) { if (!stepSlice(app, -1)) break; cur--; }
      return true;
    } catch (err2) { /* ignore */ }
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
  global.MedicalPacsApp.getCurrentSliceIndex = getCurrentSliceIndex;
  global.MedicalPacsApp.setSliceIndex = setSliceIndex;
  global.MedicalPacsApp.findNearestSliceIndex = findNearestSliceIndex;
  global.MedicalPacsApp.computeReferenceLine = computeReferenceLine;
  global.MedicalPacsApp.getSliceNormal = getSliceNormal;
  global.MedicalPacsApp.getSliceRowCol = getSliceRowCol;
  global.MedicalPacsApp.getSlicePosition = getSlicePosition;
  global.MedicalPacsApp.sliceProjection = sliceProjection;
  global.MedicalPacsApp.toNumberArray = toNumberArray;
})(window);
