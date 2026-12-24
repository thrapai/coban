---
layout: home
hero: false
---

<section class="home-section hero-section">
  <div class="hero-grid">
    <div class="hero-copy">
      <span class="badge">çoban · Albanian for herdsman</span>
      <h1>A shepherd for your<br><span>AI coding agents</span></h1>
      <p>Run coding agents in parallel from one Claude Code session, with a Git worktree for each task. One workspace, many projects, your agents, your rules.</p>
      <div class="hero-actions"><a href="/coban/getting-started">Get started</a><a href="#how">How it works</a><a href="https://github.com/thrapai/coban">View on GitHub</a></div>
    </div>
    <div id="quick-start" class="terminal">
      <div class="terminal-head">Quick start</div>
      <pre><span>$</span> uv tool install git+https://github.com/thrapai/coban
<span>$</span> coban init ~/coban-ws
<span>$</span> cd ~/coban-ws
<span>$</span> coban doctor
<span>$</span> coban up
Workspace ready at ~/coban-ws
Çoban opens in tmux · Bubi is watching</pre>
    </div>
  </div>
</section>

<section class="home-section">
  <div class="section-inner">
    <h2>Meet the flock</h2>
    <p class="section-lead">You talk to one agent. It plans, assigns and merges. The others do the work.</p>
    <div class="cast">
      <div class="cast-card"><h3>Çoban</h3><p>The Claude Code session you talk to. It turns your goal into small tasks, picks an agent for each, answers their questions and merges approved work.</p></div>
      <div class="cast-card"><h3>Sheep</h3><p>Worker agents, each on its own branch in its own Git worktree. Claude Code, Codex or any other CLI can fill any role: worker or reviewer.</p></div>
      <div class="cast-card"><h3>Bubi</h3><p>Çoban’s watchdog. Nudges idle sheep, runs project checks, starts the reviewer and barks when a task needs a decision from you.</p></div>
    </div>
  </div>
</section>

<section id="how" class="home-section">
  <div class="section-inner">
    <h2>How a task flows</h2>
    <p class="section-lead">Every change passes your checks and a review before it reaches your branch.</p>
    <div class="flow"><span>you</span><span>→</span><span>Çoban</span><span>→</span><span>task</span><span>→</span><span>sheep · worktree + branch</span><span>→</span><span>project checks</span><span>→</span><span>reviewer</span><span>→</span><span>merge</span></div>
    <p class="section-lead">Sheep questions and stuck tasks reach you through Bubi’s alerts to Çoban.</p>
    <div class="chat-sample"><code>&gt;</code> Register my project at /path/to/my/repo. Draft a task to add a test for the health endpoint and show me the plan.<br><br>Drafted T-1 for <code>python-dev</code>: owns <code>tests/test_health.py</code>, reviewer on. Say go and I start it.</div>
  </div>
</section>

<section class="home-section">
  <div class="section-inner">
    <h2>Your agents, your rules</h2>
    <div class="features">
      <a class="feature-card" href="configuration#workspace-and-project-paths"><h3>File claims</h3><span>Tasks that touch the same files wait for each other. Changes are checked against their claims before review and merge.</span><strong>Configuration →</strong></a>
      <a class="feature-card" href="runtimes#any-other-cli"><h3>Any runtime, any role</h3><span>Claude Code, Codex or another CLI, set per agent in a Markdown file. Add more with Python runtime plugins.</span><strong>Runtimes →</strong></a>
      <a class="feature-card" href="configuration#sheep-permission-prompts"><h3>Worktree-scoped permissions</h3><span>Sheep work inside their checkout. Bubi approves a prompt only when it matches your rules and its paths stay inside.</span><strong>Permission prompts →</strong></a>
      <a class="feature-card" href="usage#review-and-merge"><h3>Local merge or GitHub PRs</h3><span>Merge into a local branch with Git alone, or switch a project to PR mode with an authenticated gh.</span><strong>Usage →</strong></a>
      <a class="feature-card" href="panel"><h3>Flock panel and dashboard</h3><span>Watch and act on the flock from a tmux side pane, or view it locally in a browser.</span><strong>Panel →</strong></a>
      <a class="feature-card" href="usage#token-usage"><h3>Token usage</h3><span>See what each task, agent and review cost in tokens, across runtimes.</span><strong>Token usage →</strong></a>
    </div>
  </div>
</section>

<section class="home-section">
  <div class="requirements">
    <div><h2>What you need</h2><p>Linux or WSL2, Git, tmux, Python 3.11+, uv, and signed-in Claude Code. You also need the CLI for each sheep runtime you use. <a href="/coban/getting-started#requirements">See all requirements →</a></p></div>
    <div class="safety"><h2>Agents run commands on your machine</h2><p>Bubi can approve prompts that match your <code>prompts.approve</code> rules. Review those rules, keep commits and backups, and follow your AI providers’ terms. Coban is early-stage, single-maintainer software.</p><a href="configuration#sheep-permission-prompts">Safety and security →</a></div>
  </div>
</section>
