// The sightings map you can pan and zoom, drawn on a canvas. Downloaded when it is first opened.
// Coastlines, borders and names come from Natural Earth's 1:50m map (public domain).

// The same as COLORS in sightings.py: under 10, 100, 1,000 sightings, and more
const EXPLORE_COLORS = ['#a9d3bb', '#6fb591', '#3d8f69', '#17603f'];

class ExploreMap {
  static files = {};

  // Keeps each file for the next open, unless it failed
  static get(url, read) {
    return this.files[url] ??= fetch(url)
      .then((response) => response.ok ? read(response) : Promise.reject(Error(url)))
      .catch((error) => { delete this.files[url]; throw error; });
  }

  constructor(canvas) {
    this.canvas = canvas;
    this.context = canvas.getContext('2d');
    this.touches = new Map();
    new ResizeObserver(() => this.resize()).observe(canvas);

    const at = (e) => {
      const box = canvas.getBoundingClientRect();
      return [e.clientX - box.left, e.clientY - box.top];
    };
    canvas.onpointerdown = (e) => {
      canvas.setPointerCapture(e.pointerId);
      this.touches.set(e.pointerId, at(e));
    };
    canvas.onpointerup = canvas.onpointercancel = (e) => this.touches.delete(e.pointerId);
    canvas.onpointermove = (e) => this.move(e.pointerId, at(e));
    canvas.ondblclick = (e) => this.zoom(2, ...at(e));
    canvas.addEventListener('wheel', (e) => {
      e.preventDefault();
      // Trackpad pinches arrive as small wheel steps with ctrlKey set
      this.zoom(Math.exp(-e.deltaY * (e.ctrlKey ? 0.01 : 0.002)), ...at(e));
    }, { passive: false });
    canvas.onkeydown = (e) => {
      const pan = {
        ArrowLeft: [60, 0], ArrowRight: [-60, 0], ArrowUp: [0, 60], ArrowDown: [0, -60]
      }[e.key];
      const zoom = { '+': 1.5, '=': 1.5, '-': 1 / 1.5 }[e.key];
      if (e.ctrlKey || e.metaKey || !(pan || zoom)) return;
      e.preventDefault();
      if (pan) this.pan(...pan); else this.zoom(zoom);
    };
  }

  // Load what's missing, then start from the still map's view
  async show({ coast, borders, countries, sightings }) {
    const path = (response) => response.text().then((text) => new Path2D(text));
    const json = (response) => response.json();
    const [bird, ...background] = await Promise.all([
      ExploreMap.get(sightings, json), ExploreMap.get(coast, path),
      ExploreMap.get(borders, path), ExploreMap.get(countries, json)
    ]);
    [this.coast, this.borders, this.countries] = background;
    this.levels ??= this.group(bird.squares);
    this.start = bird.view;
    this.touches.clear();
    this.reset();
  }

  // Unpack the squares (see pack_squares in sightings.py), and add them up into bigger ones, 3 by 3
  group(packed) {
    let index = 0;
    const squares = packed.map((n) => {
      index += Math.floor(n / 16);
      return [index % 720, Math.floor(index / 720), 2 ** (n % 16)];
    });
    return [1, 3].map((size) => {
      const sums = new Map();
      for (const [x, y, count] of squares) {
        const id = Math.floor(y / size) * 720 + Math.floor(x / size);
        sums.set(id, (sums.get(id) || 0) + count);
      }
      const cells = [...sums].map(([id, count]) => [
        id % 720, Math.floor(id / 720), count < 10 ? 0 : count < 100 ? 1 : count < 1000 ? 2 : 3
      ]);
      return { degrees: size / 2, cells: cells.sort((a, b) => a[2] - b[2]) };
    });
  }

  resize() {
    const box = this.canvas.getBoundingClientRect();
    if (!box.width || !box.height) return;
    const ratio = devicePixelRatio || 1;
    this.width = box.width;
    this.height = box.height;
    this.canvas.width = box.width * ratio;
    this.canvas.height = box.height * ratio;
    if (this.moved) this.draw(); else this.reset();
  }

  reset() {
    if (!this.width || !this.start) return;
    const [west, south, east, north] = this.start;
    this.moved = false;
    // Scale is pixels per degree of latitude
    this.view = { x: (west + east) / 2, y: (south + north) / 2, scale: this.height / (north - south) };
    // The shape changes a little with the scale, so close in on the one where the width fits too
    for (let i = 0; i < 20; i++) {
      this.view.scale *= Math.min(1, this.width / ((east - west) * this.scaleX));
      this.clamp();
    }
    this.draw();
  }

  // Pixels per degree of longitude: true to shape up close, a normal flat world when far out
  get scaleX() {
    const { y, scale } = this.view;
    const far = Math.min(1, Math.max(0, (this.height / scale - 60) / 80));
    return scale * (Math.cos(y * Math.PI / 180) * (1 - far) + 0.79 * far);
  }

  pan(dx, dy) {
    if (!this.view) return;
    this.moved = true;
    this.view.x -= dx / this.scaleX;
    this.view.y += dy / this.view.scale;
    this.draw();
  }

  // Keeps the place under (px, py) where it is
  zoom(factor, px = this.width / 2, py = this.height / 2) {
    if (!this.view) return;
    const view = this.view;
    const place = () => [
      view.x + (px - this.width / 2) / this.scaleX, view.y - (py - this.height / 2) / view.scale
    ];
    this.moved = true;
    const [x, y] = place();
    view.scale *= factor;
    this.clamp();
    const [newX, newY] = place();
    view.x += x - newX;
    view.y += y - newY;
    this.draw();
  }

  move(id, now) {
    const old = this.touches.get(id);
    if (!old || !this.view) return;
    const pinch = () => {
      const [a, b] = this.touches.values();
      return [Math.hypot(a[0] - b[0], a[1] - b[1]) || 1, (a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
    };
    const fingers = this.touches.size;
    const before = fingers === 2 && pinch()[0];
    this.touches.set(id, now);
    this.pan((now[0] - old[0]) / fingers, (now[1] - old[1]) / fingers);
    if (fingers === 2) {
      const [gap, x, y] = pinch();
      this.zoom(gap / before, x, y);
    }
  }

  // Between 8 and 142 degrees of latitude, from 58 south to 84 north, like the still world map
  clamp() {
    const view = this.view;
    view.scale = Math.min(Math.max(view.scale, this.height / 142), this.height / 8);
    const half = Math.min(71, this.height / view.scale / 2);
    view.y = Math.min(84 - half, Math.max(half - 58, view.y));
    view.x = ((view.x + 180) % 360 + 360) % 360 - 180;
  }

  draw() {
    this.due ??= requestAnimationFrame(() => {
      this.due = null;
      if (this.view) this.paint();
    });
  }

  paint() {
    this.clamp();
    const { context, view, width, height, scaleX } = this;
    const scaleY = view.scale;
    const ratio = devicePixelRatio || 1;
    const X = (longitude) => width / 2 + (longitude - view.x) * scaleX;
    const Y = (latitude) => height / 2 - (latitude - view.y) * scaleY;
    // Draw the world again on whichever side of the date line the view reaches
    const reach = width / 2 / scaleX;
    const copies = [-360, 0, 360].filter((o) => view.x - reach < 180 + o && view.x + reach > o - 180);

    const flat = () => context.setTransform(ratio, 0, 0, ratio, 0, 0);
    // The paths are in hundredths of a degree
    const place = (copy) => context.setTransform(
      ratio * scaleX / 100, 0, 0, ratio * scaleY / 100, ratio * X(copy), ratio * Y(0)
    );
    const stroke = (path, lineWidth) => {
      context.strokeStyle = '#fff';
      context.lineWidth = lineWidth * 100 / scaleY;
      for (const copy of copies) { place(copy); context.stroke(path); }
    };

    flat();
    context.fillStyle = '#eef3f6';
    context.fillRect(0, 0, width, height);
    context.fillStyle = '#d9dcd6';
    for (const copy of copies) { place(copy); context.fill(this.coast); }

    flat();
    // The smallest squares that are still easy to see
    const { degrees, cells } = this.levels.find((l) => l.degrees * scaleY >= 7) || this.levels[1];
    const w = Math.max(3, degrees * scaleX) + 0.4;
    const h = Math.max(3, degrees * scaleY) + 0.4;
    for (const [column, row, shade] of cells) {
      const y = Y((row + 1) * degrees - 90);
      if (y <= -h || y >= height) continue;
      context.fillStyle = EXPLORE_COLORS[shade];
      for (const copy of copies) {
        const x = X(column * degrees - 180 + copy);
        if (x > -w && x < width) context.fillRect(x, y, w, h);
      }
    }
    stroke(this.coast, 1);
    stroke(this.borders, 1.4);

    flat();
    this.label(X, Y, copies);
  }

  // Each country is [name, rank, then places its name can go, best first]
  label(X, Y, copies) {
    const { context, width, height } = this;
    context.textAlign = 'center';
    context.textBaseline = 'middle';
    context.lineJoin = 'round';
    context.font = '600 13px system-ui, sans-serif';
    context.strokeStyle = '#ffffffd9';
    context.lineWidth = 3.5;
    context.fillStyle = '#26332c';
    // Boxes as [middle x, middle y, half width, half height], starting with the buttons
    const canvas = this.canvas.getBoundingClientRect();
    const taken = [...this.canvas.parentNode.querySelectorAll('.explore-pill')].map((pill) => {
      const box = pill.getBoundingClientRect();
      return [
        box.left - canvas.left + box.width / 2, box.top - canvas.top + box.height / 2,
        box.width / 2, box.height / 2
      ];
    });
    for (const [name, rank, ...places] of this.countries) {
      if (rank > 1.6 * Math.log2(this.view.scale) - 0.6) continue;
      const half = context.measureText(name).width / 2 + 5;
      const fits = (x, y) => x > half && x < width - half && y > 12 && y < height - 12
        && !taken.some((t) => Math.abs(t[0] - x) < t[2] + half && Math.abs(t[1] - y) < t[3] + 9);
      for (const copy of copies) {
        for (let i = 0; i < places.length; i += 2) {
          const x = X(places[i] + copy), y = Y(places[i + 1]);
          if (!fits(x, y)) continue;
          taken.push([x, y, half, 9]);
          context.strokeText(name, x, y);
          context.fillText(name, x, y);
          break;
        }
      }
    }
  }
}

let exploreMap;

function openExploreMap(dialog) {
  if (!exploreMap) {
    exploreMap = new ExploreMap(dialog.querySelector('canvas'));
    for (const button of dialog.querySelectorAll('[data-zoom]')) {
      const factor = Number(button.dataset.zoom);
      button.onclick = () => factor ? exploreMap.zoom(factor) : exploreMap.reset();
    }
  }
  return exploreMap.show(dialog.dataset);
}
