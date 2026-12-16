/* A stationary lunar relief. The terminator moves; the relay circles in front of and behind it. */
(() => {
  const canvas = document.querySelector(".relay-canvas");
  if (!canvas) return;
  const pen = canvas.getContext("2d");
  if (!pen) return;
  const {width: w, height: h} = canvas;
  const cx = w / 2, cy = h / 2, r = 36;
  const disc = document.createElement("canvas");
  disc.width = disc.height = r * 2 + 1;
  const surface = disc.getContext("2d");
  if (!surface) return;
  const pixels = surface.createImageData(disc.width, disc.height);
  const tones = [0x132721, 0x18332b, 0x224537, 0x315a47, 0x47795b,
    0x689878, 0x8cb28a, 0xa6cba0, 0xc7deb0, 0xe0ecc4];
  const craters = [[-.44,-.46,.18],[.43,-.45,.22],[.56,.29,.16],[.24,.36,.11],
    [.18,-.74,.09],[-.55,.39,.14],[.02,-.12,.095],[-.08,.68,.15],[.72,-.15,.09]];
  const bayer = [0, 8, 2, 10, 12, 4, 14, 6, 3, 11, 1, 9, 15, 7, 13, 5];
  const relief = [];
  for (let y = -r; y <= r; y++) for (let x = -r; x <= r; x++) {
    const u = x/r, v = y/r, z2 = 1-u*u-v*v;
    if (z2 < 0) continue;
    const z = Math.sqrt(z2);
    let grain = .22*Math.sin(12*u+5*v)*Math.cos(9*v-3*u) + .19*Math.sin(18*v+11*u);
    for (const [a,b,s] of craters) {
      const dx = (u-a)/s, dy = (v-b)/s, d = Math.hypot(dx,dy);
      if (d < .77) grain -= .66;
      else if (d < 1.12) grain += .22 + 1.05*(dy-dx);
    }
    const i = 4*((y+r)*disc.width+x+r);
    relief.push([i,u,v,z,grain,(bayer[((y+r)%4)*4+(x+r)%4]/16-.47)*.95]);
  }
  let lastPhase;
  function lightMoon(phase) {
    if (phase === lastPhase) return;
    lastPhase = phase;
    const tilt = phase/96;
    for (const [i,u,v,z,grain,dither] of relief) {
      const sun = .86*u-.42*v+tilt*z;
      const value = Math.max(0,Math.min(9,Math.floor(
        1.1 + 6.5*Math.max(0,sun) + (sun > 0 ? 1.55 : 0) +
        (z < .21 ? 1.15 : 0) + grain*(sun > 0 ? 1.45 : .65) + dither)));
      const c = tones[value];
      pixels.data.set([c>>16, (c>>8)&255, c&255, 255],i);
    }
    surface.putImageData(pixels,0,0);
  }
  const box = (x,y,width,height,color) => {
    pen.fillStyle = color;
    pen.fillRect(Math.round(x),Math.round(y),width,height);
  };
  // Rotated elliptical ground track; the far half is occluded by the lunar disc.
  function position(t) {
    const x = 76*Math.cos(t), y = 16*Math.sin(t);
    return [cx + .959*x + .283*y, cy - .283*x + .959*y];
  }
  function arc(front) {
    for (let i = 0; i < 320; i++) {
      const t = i*Math.PI/160;
      if ((Math.sin(t) >= 0) !== front || i%12 > 7) continue;
      const [x,y] = position(t);
      box(x,y,1,1,front ? "#67917c" : "#345748");
    }
  }
  function satellite(t) {
    const [x,y] = position(t);
    box(x-5,y,11,1,"#749c84");
    box(x-6,y-1,3,3,"#7ba492"); box(x+4,y-1,3,3,"#7ba492");
    box(x-1,y-2,3,5,"#d7ecc9"); box(x,y-3,1,1,"#e8f4dc");
  }
  const stars = [[8,32],[20,68],[33,19],[45,80],[56,5],[71,26],[121,8],[134,77],
    [154,23],[162,62],[179,41],[188,12],[188,79],[11,9],[66,67],[155,82],[30,48]];
  function draw(ms) {
    pen.clearRect(0,0,w,h);
    for (const [x,y] of stars) box(x,y,1,1,"#6b8d78");
    for (const [x,y] of [[29,29],[165,59]]) {
      box(x-2,y,5,1,"#86a38d"); box(x,y-2,1,5,"#86a38d");
    }
    const t = .55 + ms * 2*Math.PI/19500, front = Math.sin(t)>=0;
    arc(false);
    if (!front) satellite(t);
    lightMoon(Math.round(-23+16*Math.sin(ms*2*Math.PI/46000)));
    pen.drawImage(disc,cx-r,cy-r);
    arc(true);
    if (front) satellite(t);
  }
  const reduce = matchMedia("(prefers-reduced-motion: reduce)");
  let visible = false, timer, origin, elapsed = 0;
  function playback() {
    const now = performance.now();
    if (timer !== undefined) {
      elapsed += now-origin;
      clearInterval(timer);
      timer = undefined;
    }
    if (visible && !document.hidden && !reduce.matches) {
      origin = now;
      timer = setInterval(() => draw(elapsed+performance.now()-origin),100);
    }
  }
  draw(0);
  canvas.parentElement.classList.add("relay-ready");
  new IntersectionObserver(([entry]) => {
    visible = entry.isIntersecting;
    playback();
  }).observe(canvas);
  reduce.addEventListener("change",playback);
  document.addEventListener("visibilitychange",playback);
})();
