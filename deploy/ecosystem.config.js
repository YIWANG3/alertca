// PM2 processes for the GCP server (repo in ~/alertca, venv in ~/alertca/.venv):
//   pm2 start deploy/ecosystem.config.js && pm2 save
// The worker records, sweeps, renders and uploads; the web process serves the API and the
// day strips to the Cloudflare Tunnel on localhost:8080. Both read .env and config.toml.
const cwd = __dirname + "/..";
const py = cwd + "/.venv/bin/python";

module.exports = {
  apps: [
    {
      name: "alertca-worker",
      cwd,
      script: py,
      args: "-m alertca run",
      interpreter: "none",
      autorestart: true,
      restart_delay: 30000,
      max_memory_restart: "2500M",
      out_file: cwd + "/data/worker.out.log",
      error_file: cwd + "/data/worker.log",
      time: true,
    },
    {
      name: "alertca-web",
      cwd,
      script: py,
      args: "-m alertca serve --host 127.0.0.1 --port 8080",
      interpreter: "none",
      autorestart: true,
      restart_delay: 5000,
      out_file: cwd + "/data/web.out.log",
      error_file: cwd + "/data/web.log",
      time: true,
    },
  ],
};
