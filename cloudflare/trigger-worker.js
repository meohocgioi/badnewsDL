// Cloudflare Worker "badnews-trigger" (copy kept here for reference; it runs on Cloudflare).
// Cron trigger: 41 1 * * *  (= 08:41 Vietnam time, once a day)
// Secret: GH_TOKEN = fine-grained GitHub token, repo badnewsDL only, Actions: Read and write.
// It does the same thing as pressing "Run workflow".
export default {
  async scheduled(event, env, ctx) {
    if (!env.GH_TOKEN) { console.error("GH_TOKEN secret is not set yet"); return; }
    const r = await fetch("https://api.github.com/repos/meohocgioi/badnewsDL/actions/workflows/saver.yml/dispatches", {
      method: "POST",
      headers: {
        "Authorization": "Bearer " + env.GH_TOKEN,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "badnews-trigger",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ ref: "main" }),
    });
    if (r.status === 204) console.log("workflow started");
    else console.error("GitHub answered " + r.status + ": " + (await r.text()).slice(0, 300));
  },
  async fetch() { return new Response("badnews-trigger: cron only", { status: 200 }); },
};
