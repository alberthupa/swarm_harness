'use strict';

// Project a moving bundle of particle orbits onto the intro canvas.
(() => {
  const canvas = document.querySelector('.swarm-field canvas');
  const context = canvas.getContext('2d');
  if (!context) return;

  const control = document.querySelector('.motion');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  let paused = reduced.matches;
  let visible = false;
  let frame, lastTime, elapsed = 0;
  const { sin, cos, PI } = Math;

  // A fixed seed keeps the initial composition stable across visits and resizes.
  let seed = 43;
  function random() {
    seed = seed * 16807 % 2147483647;
    return seed / 2147483647;
  }

  // Batch particles by ink and opacity to avoid a draw call for every dot.
  const layers = Array.from({ length: 8 }, () => []);
  for (let row = 0; row < 64; row++) {
    const strand = row / 64;
    const scatter = row % 5 === 0;
    for (let i = 0; i < 180; i++) {
      const spread = scatter ? random() ** 2 * 120 : 0.8;
      layers[(row >= 50 ? 4 : 0) + (scatter ? 0 : 1 + Math.floor(random() * 3))].push({
        phase: (i + random() * 0.4) * PI / 90,
        strand,
        x: (random() - 0.5) * spread,
        y: (random() - 0.5) * spread,
        radius: (row >= 50 ? 1.16 : 0.79) + random() ** 3 * 1.12
      });
    }
  }

  function draw() {
    const scale = Math.min(canvas.width / 620, canvas.height / 460);
    context.resetTransform();
    context.clearRect(0, 0, canvas.width, canvas.height);
    context.translate(canvas.width / 2, canvas.height / 2);
    context.scale(scale, scale);
    context.rotate(-0.38);
    const time = elapsed / 1000;
    layers.forEach((points, layer) => {
      context.fillStyle = layer < 4 ? '#161814' : '#ff4900';
      context.globalAlpha = [0.35, 0.65, 0.83, 1][layer % 4];
      context.beginPath();
      for (const point of points) {
        const u = point.phase + time * 0.087;
        const twist = 2 * u + time * 0.24 + point.strand * 4.7;
        const radius = 176 + 69 * cos(twist) + 22 * sin(3 * u + time * 0.2);
        const x = radius * cos(u) + point.x;
        const y = radius * sin(u) * 0.52 + 72 * sin(twist) + point.y;
        const depth = 0.78 + 0.22 * sin(u);
        const size = point.radius * depth;
        context.moveTo(x + size, y);
        context.arc(x, y, size, 0, 2 * PI);
      }
      context.fill();
    });
  }

  function animate(now) {
    if (now - lastTime >= 1000 / 30 - 1) {
      elapsed += Math.min(now - lastTime, 80);
      lastTime = now;
      draw();
    }
    frame = requestAnimationFrame(animate);
  }

  function syncMotion() {
    cancelAnimationFrame(frame);
    control.hidden = false;
    control.classList.toggle('paused', paused);
    control.setAttribute('aria-label', paused ? 'Play animation' : 'Pause animation');
    if (visible && !paused && !document.hidden) {
      lastTime = performance.now();
      frame = requestAnimationFrame(animate);
    }
  }

  new ResizeObserver(([{ contentRect }]) => {
    if (!contentRect.width) return;
    const ratio = Math.min(devicePixelRatio, 2);
    canvas.width = contentRect.width * ratio;
    canvas.height = contentRect.height * ratio;
    draw();
  }).observe(canvas);

  new IntersectionObserver(([entry]) => {
    visible = entry.isIntersecting;
    syncMotion();
  }).observe(canvas);

  control.addEventListener('click', () => {
    paused = !paused;
    syncMotion();
  });
  document.addEventListener('visibilitychange', syncMotion);
  reduced.addEventListener('change', () => {
    paused = reduced.matches;
    syncMotion();
  });
})();
