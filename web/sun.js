// Solar position and next sunrise/sunset (NOAA algorithm, same as alertca/sun.py).

const rad = (d) => (d * Math.PI) / 180;
const deg = (r) => (r * 180) / Math.PI;
const HORIZON = -0.833; // upper limb on the horizon, with refraction

export function solarPosition(date, lat, lon) {
  const jd = date.getTime() / 86400000 + 2440587.5;
  const jc = (jd - 2451545) / 36525;
  const meanLong = (((280.46646 + jc * (36000.76983 + jc * 0.0003032)) % 360) + 360) % 360;
  const meanAnom = 357.52911 + jc * (35999.05029 - 0.0001537 * jc);
  const ecc = 0.016708634 - jc * (0.000042037 + 0.0000001267 * jc);
  const m = rad(meanAnom);
  const center =
    Math.sin(m) * (1.914602 - jc * (0.004817 + 0.000014 * jc)) +
    Math.sin(2 * m) * (0.019993 - 0.000101 * jc) +
    Math.sin(3 * m) * 0.000289;
  const omega = rad(125.04 - 1934.136 * jc);
  const appLong = meanLong + center - 0.00569 - 0.00478 * Math.sin(omega);
  const meanObliq = 23 + (26 + (21.448 - jc * (46.815 + jc * (0.00059 - jc * 0.001813))) / 60) / 60;
  const obliq = rad(meanObliq + 0.00256 * Math.cos(omega));
  const decl = Math.asin(Math.sin(obliq) * Math.sin(rad(appLong)));
  const y = Math.tan(obliq / 2) ** 2;
  const l0 = rad(meanLong);
  const eqTime =
    4 *
    deg(
      y * Math.sin(2 * l0) -
        2 * ecc * Math.sin(m) +
        4 * ecc * y * Math.sin(m) * Math.cos(2 * l0) -
        0.5 * y * y * Math.sin(4 * l0) -
        1.25 * ecc * ecc * Math.sin(2 * m),
    );
  const minutes =
    date.getUTCHours() * 60 + date.getUTCMinutes() + date.getUTCSeconds() / 60 + date.getUTCMilliseconds() / 60000;
  const trueSolar = (((minutes + eqTime + 4 * lon) % 1440) + 1440) % 1440;
  const hourAngle = trueSolar / 4 - 180;
  const phi = rad(lat);
  const cosZen =
    Math.sin(phi) * Math.sin(decl) + Math.cos(phi) * Math.cos(decl) * Math.cos(rad(hourAngle));
  const zen = Math.acos(Math.max(-1, Math.min(1, cosZen)));
  const elevation = 90 - deg(zen);
  const denom = Math.cos(phi) * Math.sin(zen);
  let azimuth = 180;
  if (Math.abs(denom) > 1e-9) {
    const cosAz = (Math.sin(phi) * Math.cos(zen) - Math.sin(decl)) / denom;
    const a = deg(Math.acos(Math.max(-1, Math.min(1, cosAz))));
    azimuth = hourAngle > 0 ? (a + 180) % 360 : (540 - a) % 360;
  }
  return { azimuth, elevation };
}

const above = (t, lat, lon) => solarPosition(new Date(t), lat, lon).elevation - HORIZON;

/** Next sunrise or sunset after `from` (ms), searched over 36 h. Returns ms or null. */
export function nextEvent(from, lat, lon, kind) {
  const step = 10 * 60000;
  let t0 = from;
  let e0 = above(t0, lat, lon);
  for (let i = 0; i < 36 * 6; i++) {
    const t1 = t0 + step;
    const e1 = above(t1, lat, lon);
    const hit = kind === "sunrise" ? e0 < 0 && e1 >= 0 : e0 > 0 && e1 <= 0;
    if (hit) {
      let lo = t0, hi = t1;
      for (let k = 0; k < 20; k++) {
        const mid = (lo + hi) / 2;
        if (above(mid, lat, lon) > 0 === (kind === "sunrise")) hi = mid;
        else lo = mid;
      }
      return Math.round((lo + hi) / 2);
    }
    t0 = t1;
    e0 = e1;
  }
  return null;
}

/** The sunrise or sunset that is coming up, or that ended less than `graceMin` ago. */
export function currentEvent(now, lat, lon, graceMin = 45) {
  const from = now - graceMin * 60000;
  const evs = ["sunrise", "sunset"]
    .map((kind) => ({ kind, t: nextEvent(from, lat, lon, kind) }))
    .filter((e) => e.t !== null)
    .sort((a, b) => a.t - b.t);
  return evs[0] || null;
}

export function angleDiff(a, b) {
  return ((((a - b + 180) % 360) + 360) % 360) - 180;
}
