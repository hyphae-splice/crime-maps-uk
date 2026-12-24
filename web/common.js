// Shared by the map page and the district pages.
const el = (tag, props = {}, ...kids) => { const n = Object.assign(document.createElement(tag), props); n.append(...kids); return n; };
const num = v => v == null ? 'No data' : v.toLocaleString('en-GB', { minimumFractionDigits: v < 10 ? 1 : 0, maximumFractionDigits: v < 10 ? 1 : 0 });
const month = (d, style = 'short') => new Date(d + 'T00:00Z').toLocaleDateString('en-GB', { month: style, year: 'numeric', timeZone: 'UTC' });
const year = d => `${d.slice(0, 4)}/${String(+d.slice(2, 4) + 1).padStart(2, '0')}`;     // a year that starts in April
const change = v => v == null ? '–' : (Math.round(v) > 0 ? '+' : Math.round(v) < 0 ? '−' : '') + Math.abs(v).toFixed(0) + '%';

// Says where a filled figure came from.
const origin = a => a.year_end ? `${a.source} figures, 12 months to ${month(a.year_end)}`
  : `Includes ${a.source} figures for ${a.filled} of ${a.months} months`;

// Draws a line chart. data: { months, annual, lines: [{ name, colour, rates, filled }] }.
// In "filled", 1 is a quarter spread over its months (drawn dashed) and 2 is the force's own count.
function drawChart(box, data) {
  const lines = data.lines.map(l => ({ filled: [], ...l }));
  if (!lines.some(l => l.rates.some(v => v != null))) return box.replaceChildren(el('p', { className: 'muted', textContent: 'No figures to draw.' }));
  const W = Math.max(280, box.clientWidth || 364), H = W > 500 ? 220 : 170, L = 34, R = 8, T = 10, B = 22, months = data.months;
  const max = Math.max(0.01, ...lines.flatMap(l => l.rates.filter(v => v != null)));
  const unit = 10 ** Math.floor(Math.log10(max / 3)), step = [1, 2, 5, 10].map(m => m * unit).find(s => max / s <= 4);
  const top = Math.ceil(max / step) * step;
  const x = i => L + i * (W - L - R) / (months.length - 1), y = v => T + (1 - v / top) * (H - T - B);
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', `0 0 ${W} ${H}`); svg.setAttribute('role', 'img');
  svg.setAttribute('aria-label', `${data.annual ? 'Yearly' : 'Monthly'} crimes per 1,000 residents for ` + lines.map(l => l.name).join(', '));
  const add = (tag, attrs, text) => { const n = document.createElementNS(svg.namespaceURI, tag); for (const k in attrs) n.setAttribute(k, attrs[k]); if (text) n.textContent = text; svg.append(n); return n; };
  for (let v = 0; v <= top + step / 2; v += step) {
    add('line', { x1: L, x2: W - R, y1: y(v), y2: y(v), stroke: '#e6e6e6' });
    add('text', { x: L - 6, y: y(v) + 4, 'text-anchor': 'end', 'font-size': 11, fill: '#5c5c5c' }, String(+v.toPrecision(3)));
  }
  const tick = (i, text) => add('text', { x: Math.min(x(i), W - 24), y: H - 6, 'text-anchor': 'middle', 'font-size': 11, fill: '#5c5c5c' }, text);
  months.forEach((m, i) => {
    if (data.annual) { if ((months.length - 1 - i) % 3 === 0) tick(i, year(m)); }
    else if (m.slice(5, 7) === '01') tick(i, 'Jan ' + m.slice(0, 4));
  });
  lines.forEach(l => {
    // Dashed wherever either end of a step is a Home Office quarterly average.
    let solid = '', dashed = '';
    l.rates.forEach((v, i) => {
      const was = l.rates[i - 1];
      if (v == null) return;
      if (was == null) { if (l.rates[i + 1] == null) solid += `M${x(i)} ${y(v)}h0.01`; return; }
      const step = `M${x(i - 1).toFixed(1)} ${y(was).toFixed(1)}L${x(i).toFixed(1)} ${y(v).toFixed(1)}`;
      if (l.filled[i] === 1 || l.filled[i - 1] === 1) dashed += step; else solid += step;
    });
    const look = { fill: 'none', style: `stroke:${l.colour}`, 'stroke-width': 2, 'stroke-linecap': 'round' };
    if (solid) add('path', { ...look, d: solid });
    if (dashed) add('path', { ...look, d: dashed, 'stroke-dasharray': '3 4' });
  });
  const cross = add('line', { y1: T, y2: H - B, stroke: '#949494', visibility: 'hidden' }), tip = el('div', { id: 'tip', hidden: true });
  svg.onpointermove = svg.onpointerdown = e => {
    const box = svg.getBoundingClientRect(), i = Math.max(0, Math.min(months.length - 1, Math.round(((e.clientX - box.left) * W / box.width - L) / (W - L - R) * (months.length - 1))));
    cross.setAttribute('x1', x(i)); cross.setAttribute('x2', x(i)); cross.setAttribute('visibility', 'visible');
    tip.replaceChildren(el('div', { className: 'muted', textContent: data.annual ? year(months[i]) : month(months[i], 'long') }),
      ...lines.map(l => el('div', { textContent: `${l.name}: ${l.rates[i] == null ? 'no data' : l.rates[i].toFixed(2) + ['', ' (Home Office)', ' (from the force)'][l.filled[i] ?? 0]}` })));
    tip.hidden = false;
    const at = x(i) * box.width / W;
    tip.style.left = Math.max(0, at > box.width / 2 ? at - tip.offsetWidth - 10 : at + 10) + 'px';
  };
  svg.onpointerleave = () => { tip.hidden = true; cross.setAttribute('visibility', 'hidden'); };
  box.replaceChildren(svg, tip);
}
