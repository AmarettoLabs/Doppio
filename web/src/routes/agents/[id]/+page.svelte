<script lang="ts">
	import { page } from '$app/state';
	import { api, TRIGGERS, type AgentEvent, type AgentView, type Task } from '#lib/api';
	import AgentSkills from '#lib/AgentSkills.svelte';
	import PollTimer from '#lib/PollTimer.svelte';

	let agent = $state<AgentView | null>(null);
	const PAGE = 5;
	let tasks = $state<Task[]>([]);
	let taskTotal = $state(0);
	let taskShown = $state(PAGE); // newest N; "Load older" adds a page
	// The poll refreshes at most the newest POLLED rows; older pages are
	// fetched once and kept as they are (finished tasks don't change).
	const POLLED = 100;
	let olderTasks = $state<Task[]>([]);
	let loadingOlder = $state(false);
	let events = $state<AgentEvent[]>([]);
	let error = $state('');
	let taskInput = $state('');
	let filter = $state<'all' | 'discussion' | 'logs'>('all');
	let streamEl = $state<HTMLElement | null>(null);
	let busy = $state(''); // action in flight: start/stop/restart/delete/run
	let notice = $state('');

	const id = $derived(page.params.id ?? '');

	async function load() {
		try {
			agent = await api.agent(id);
			// The poll re-fetches the newest rows on screen (up to POLLED).
			const p = await api.tasks(id, 0, Math.min(taskShown, POLLED));
			const head = new Set(p.tasks.map((t) => t.id));
			tasks = [...p.tasks, ...olderTasks.filter((t) => !head.has(t.id))];
			taskTotal = p.total;
			error = '';
		} catch (e) {
			error = String(e instanceof Error ? e.message : e);
		}
	}

	async function loadOlder() {
		// Fetch the next page of tasks and their logs, and widen the table
		// only once both arrive, so a failed fetch leaves Load older there to
		// retry. The stream replays only the newest tasks' logs.
		const offset = taskShown;
		const generation = streamGeneration;
		loadingOlder = true;
		try {
			const [older, page] = await Promise.all([
				api.taskEvents(id, offset, PAGE),
				api.tasks(id, offset, PAGE)
			]);
			if (generation === streamGeneration) {
				taskShown = offset + PAGE;
				// Rows past POLLED aren't refreshed by the poll: keep this page's.
				olderTasks = [...olderTasks, ...page.tasks.slice(Math.max(0, POLLED - offset))];
				addEvents(older);
				await load();
			}
		} catch (e) {
			error = String(e instanceof Error ? e.message : e);
		} finally {
			loadingOlder = false;
		}
	}

	function showFewer() {
		taskShown = PAGE;
		olderTasks = [];
		load();
		streamGeneration++; // drop an older-log request still in flight
		streamKey++; // reconnect: the replay holds only the newest tasks' logs
	}

	$effect(() => {
		load();
		const t = setInterval(load, 5000);
		return () => clearInterval(t);
	});

	// live event stream (SSE); the server replays the newest tasks' logs on
	// (re)connect, so dedupe by event id. Incoming events are queued and
	// applied once per animation frame: re-rendering (and re-scrolling) the
	// stream for every single event of a replay freezes the page.
	const seenIds = new Set<number>();
	let queued: AgentEvent[] = [];
	let frame = 0;
	let streamKey = $state(0);
	// Bumped whenever the stream resets (another agent, Show fewer): an older
	// log request started before then is discarded when it returns.
	let streamGeneration = 0;

	function addEvents(list: AgentEvent[]) {
		for (const ev of list) {
			if (seenIds.has(ev.id)) continue;
			seenIds.add(ev.id);
			queued.push(ev);
		}
		if (queued.length && !frame) frame = requestAnimationFrame(flushEvents);
	}

	function flushEvents() {
		frame = 0;
		const batch = queued;
		queued = [];
		const merged = [...events, ...batch];
		// Older tasks' logs (Load older) can arrive after newer events, also
		// within one batch: sort unless the batch already continues in order.
		let last = events.length ? events[events.length - 1].id : 0;
		let ordered = true;
		for (const ev of batch) {
			if (ev.id < last) ordered = false;
			last = ev.id;
		}
		if (!ordered) merged.sort((a, b) => a.id - b.id);
		events = merged;
	}

	$effect(() => {
		streamKey; // track: Show fewer reconnects
		streamGeneration++;
		events = [];
		seenIds.clear();
		queued = [];
		const es = new EventSource(`/api/agents/${id}/stream`);
		es.onmessage = (m) => addEvents([JSON.parse(m.data) as AgentEvent]);
		return () => {
			es.close();
			cancelAnimationFrame(frame);
			frame = 0;
		};
	});

	// auto-scroll the stream
	$effect(() => {
		events.length; // track
		if (streamEl) streamEl.scrollTop = streamEl.scrollHeight;
	});

	const filtered = $derived(
		events.filter((e) => {
			if (filter === 'discussion') return e.type === 'user' || e.type === 'assistant';
			if (filter === 'logs') return e.type !== 'user' && e.type !== 'assistant';
			return true;
		})
	);

	async function act(op: 'start' | 'stop' | 'restart') {
		if (busy) return;
		busy = op;
		notice = `${op} in progress…`;
		try {
			await api.action(id, op);
			error = '';
			notice = `${op} done`;
		} catch (e) {
			error = String(e instanceof Error ? e.message : e);
		} finally {
			busy = '';
		}
		load();
		setTimeout(() => (notice = ''), 4000);
	}

	async function runTask() {
		if (!taskInput.trim() || busy) return;
		busy = 'run';
		notice = 'Task queued…';
		try {
			await api.createTask(id, taskInput.trim());
			taskInput = '';
			error = '';
			load();
		} catch (e) {
			error = String(e instanceof Error ? e.message : e);
		} finally {
			busy = '';
		}
		setTimeout(() => (notice = ''), 4000);
	}

	async function del() {
		if (busy) return;
		if (!confirm('Delete this agent, its tasks and its event history?')) return;
		busy = 'delete';
		notice = 'Deleting…';
		try {
			await api.deleteAgent(id);
			location.href = '/';
		} catch (e) {
			error = String(e instanceof Error ? e.message : e);
			busy = '';
			notice = '';
		}
	}
</script>

{#if agent}
	<div class="row" style="justify-content: space-between">
		<h1>{agent.name} <span class="badge {agent.status}">{agent.status}</span></h1>
		<div class="row">
			{#if busy === 'start' || busy === 'stop' || busy === 'restart' || busy === 'delete'}
				<button disabled><span class="spinner"></span>{busy}…</button>
			{:else}
				{#if agent.status === 'running'}
					<button class="ghost" onclick={() => act('stop')}>Stop</button>
				{:else}
					<button onclick={() => act('start')}>Start</button>
				{/if}
				<button class="ghost" onclick={() => act('restart')}>Restart</button>
				<a class="btn ghost" href="/agents/{agent.id}/edit">Edit</a>
				<button class="danger" onclick={del}>Delete</button>
			{/if}
		</div>
	</div>
	{#if notice}<p class="muted">{notice}</p>{/if}
	{#if error}<p class="err">{error}</p>{/if}
	{#if agent.error}<p class="err">{agent.error}</p>{/if}
	{#if agent.restartPending}
		<p class="pending">Restart pending: the saved settings apply after the current work.</p>
	{/if}

	<h2>Configuration</h2>
	<div class="panel">
		<dl class="summary">
			<dt>Engine</dt><dd>{agent.engine === 'doppio' ? 'Doppio loop' : agent.engine} · {agent.taskMinutes} min per task</dd>
			<dt>Model</dt><dd>{agent.provider}/{agent.model}{agent.apiBase ? ` (${agent.apiBase})` : ''} · token {agent.accountId ? 'via account' : agent.hasApiToken ? 'set' : 'missing'}</dd>
			{#if agent.accountId}
				<dt>Account</dt><dd><a href="/accounts">{agent.accountName ?? agent.accountId}</a></dd>
			{/if}
			<dt>Emails</dt><dd>{agent.emails?.join(', ') || '—'}</dd>
			<dt>Git</dt><dd>{agent.gitProvider && agent.gitProvider !== 'none' ? `${agent.gitProvider} @${agent.gitLogin ?? ''} · token ${agent.hasGitToken ? 'set' : 'missing'} · repos ${(agent.gitRepos ?? []).join(', ') || '—'}${agent.ownerLogin ? ` · owner @${agent.ownerLogin}` : ''}` : '—'}</dd>
			{#if agent.gitProvider && agent.gitProvider !== 'none'}
				<dt>Responds to</dt><dd>{TRIGGERS.filter((t) => agent?.triggers?.includes(t.id)).map((t) => t.label).join(', ') || '—'}</dd>
			{/if}
			<dt>Poll</dt><dd>every {agent.pollSeconds}s</dd>
			<dt>Next git check</dt><dd>
				{#if agent.gitProvider && agent.gitProvider !== 'none'}
					<PollTimer nextPollAt={agent.nextPollAt} pollSeconds={agent.pollSeconds} running={agent.status === 'running'} working={agent.working} textOnly />
				{:else}
					<span class="muted">git not configured</span>
				{/if}
			</dd>
			<dt>Tool calls</dt><dd>{agent.toolCallMode || 'detect (built-in, fallback JSON)'}</dd>
			<dt>Max reply tokens</dt><dd>{agent.maxReplyTokens || `${agent.defaultMaxReplyTokens} (default)`}</dd>
			<dt>Max turns</dt><dd>{agent.maxTurns === -1 ? 'unlimited (context limit)' : agent.maxTurns}</dd>
			<dt>Persona</dt><dd class="muted">{agent.persona.slice(0, 300)}{agent.persona.length > 300 ? '…' : ''}</dd>
			<dt>Task</dt><dd class="muted">{agent.task.slice(0, 300)}{agent.task.length > 300 ? '…' : ''}</dd>
		</dl>
	</div>

	{#key agent.id}
		<AgentSkills {agent} onSaved={load} />
	{/key}

	<h2>Run a task</h2>
	<div class="panel">
		<textarea bind:value={taskInput} placeholder="Ask this agent to do something… (queued; the running container picks it up within a few seconds)"></textarea>
		<div class="row" style="margin-top:0.5rem">
			<button onclick={runTask} disabled={!taskInput.trim() || agent.status !== 'running' || busy === 'run'}>
				{#if busy === 'run'}<span class="spinner"></span>Queuing…{:else}Run{/if}
			</button>
			{#if agent.status !== 'running'}<span class="muted">start the agent first</span>{/if}
		</div>
	</div>

	<h2>Tasks</h2>
	{#if taskTotal === 0}
		<p class="muted">No tasks yet.</p>
	{:else}
		<div class="table-wrap">
		<table class="tasks">
			<thead><tr><th>Status</th><th>Kind</th><th>Title</th><th>Created</th><th>Output / error</th></tr></thead>
			<tbody>
				{#each tasks as t (t.id)}
					<tr>
						<td><span class="badge {t.status}">{t.status}</span></td>
						<td>{t.kind}{t.source ? ` · ${t.source}` : ''}</td>
						<td>{t.title}</td>
						<td class="muted nowrap">{new Date(t.createdAt).toLocaleString()}</td>
						<td class="muted">{t.error ? `⚠ ${t.error}` : (t.output ?? '').slice(0, 200)}</td>
					</tr>
				{/each}
			</tbody>
		</table>
		</div>
		{#if taskTotal > PAGE}
			<div class="row pager">
				<span class="muted">{tasks.length} of {taskTotal}</span>
				{#if tasks.length < taskTotal}
					<button class="ghost" onclick={loadOlder} disabled={loadingOlder}>
						{#if loadingOlder}<span class="spinner"></span>Loading…{:else}Load older{/if}
					</button>
				{/if}
				{#if taskShown > PAGE}
					<button class="ghost" onclick={showFewer}>Show fewer</button>
				{/if}
			</div>
		{/if}
	{/if}

	<h2>Live stream</h2>
	<div class="filters">
		<button class={filter === 'all' ? 'active' : ''} onclick={() => (filter = 'all')}>All</button>
		<button class={filter === 'discussion' ? 'active' : ''} onclick={() => (filter = 'discussion')}>Discussion</button>
		<button class={filter === 'logs' ? 'active' : ''} onclick={() => (filter = 'logs')}>Logs & actions</button>
	</div>
	<div class="stream" bind:this={streamEl}>
		{#each filtered as ev (ev.id)}
			<div class="ev {ev.type}">
				<span class="t">{new Date(ev.ts).toLocaleTimeString()} #{ev.id}</span>
				<span class="c">{ev.content}</span>
			</div>
		{:else}
			<div class="ev log"><span class="c muted">No events yet. Start the agent to see live logs and discussions.</span></div>
		{/each}
	</div>
{:else}
	<p class="muted">Loading…</p>
{/if}
