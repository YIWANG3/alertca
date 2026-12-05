// Where the site reads its data. `api` is the backend (follows, replays, recordings).
// `media` is where videos and posters load from: the backend overrides it with
// storage.public_url (the R2 bucket's public URL) when that is set.
window.SKY_CONFIG = {
  // The site's name, and the region its cameras are in (shown under the name).
  brand: "天色",
  region: "加州",
  api: "/api",
  media: "/media/",
  source: "https://cameras.alertcalifornia.org",
  timezone: "America/Los_Angeles",
  home: [34.05, -118.25],
  // Google Map Tiles API key for the satellite basemap; empty = dark OpenFreeMap map only.
  // `python -m alertca serve` fills it from ALERTCA_GOOGLE_MAPS_KEY, so it can stay in .env.
  googleMapsKey: "",
};
