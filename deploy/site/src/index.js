// Static files come from web/ (assets). The API, the day strips, /config.js and any media
// still on the server go to the backend through the VPC binding, so the site, the API and
// the admin login cookie share one origin. Videos in R2 load from storage.public_url.
const BACKEND = [/^\/api\//, /^\/strip\//, /^\/media\//, /^\/config\.js$/];

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (!BACKEND.some((re) => re.test(url.pathname))) return env.ASSETS.fetch(request);

    const headers = new Headers(request.headers);
    headers.set("X-Forwarded-Host", url.host);
    headers.set("X-Forwarded-Proto", "https");
    // The host only fills the Host header; the VPC service decides where it goes.
    const target = `http://${url.host}${url.pathname}${url.search}`;
    const body = ["GET", "HEAD"].includes(request.method) ? undefined : request.body;
    try {
      return await env.BACKEND.fetch(new Request(target, {
        method: request.method, headers, body, redirect: "manual",
      }));
    } catch (e) {
      return Response.json({ error: `后端暂时连不上（${e.message}）` }, { status: 502 });
    }
  },
};
