<script lang="ts">
	import { api, splitList, TRIGGERS, type AgentView, type SkillSummary } from '#lib/api';

	let { agent, onSaved }: { agent: AgentView; onSaved: () => Promise<void> } = $props();
	const triggers = [...TRIGGERS, { id: 'portal', label: 'Portal tasks' }];

	let library = $state<SkillSummary[]>([]);
	let choices = $state<{ skillId: string; selected: boolean; triggers: string[]; repos: string }[]>([]);
	let editing = $state(false);
	let busy = $state(false);
	let error = $state('');
	let notice = $state('');

	async function edit() {
		busy = true;
		error = '';
		notice = '';
		try {
			library = await api.skills();
			choices = library.map(({ id }) => {
				const assignment = agent.skills?.find((skill) => skill.skillId === id);
				return {
					skillId: id,
					selected: !!assignment,
					triggers: [...(assignment?.triggers ?? [])],
					repos: assignment?.repos?.join(', ') ?? ''
				};
			});
			editing = true;
		} catch (e) {
			error = String(e instanceof Error ? e.message : e);
		} finally {
			busy = false;
		}
	}

	async function save() {
		busy = true;
		error = '';
		try {
			await api.setAgentSkills(agent.id, choices.filter(({ selected }) => selected)
				.map(({ skillId, triggers, repos }) => ({ skillId, triggers, repos: splitList(repos) })));
			await onSaved();
			editing = false;
			notice = 'Skills saved. Changes apply from the next task.';
		} catch (e) {
			error = String(e instanceof Error ? e.message : e);
		} finally {
			busy = false;
		}
	}
</script>

<h2>Skills</h2>
<div class="panel">
	{#if error}<p class="err" role="alert">{error}</p>{/if}
	{#if notice}<p role="status">{notice}</p>{/if}
	{#if editing}
		{#if library.length === 0}
			<p>No skills yet. <a href="/skills">Open the Skills library</a>.</p>
		{:else}
			<form onsubmit={(e) => { e.preventDefault(); save(); }}>
				{#each choices as choice, i (choice.skillId)}
					<div class="field">
						<label><input type="checkbox" bind:checked={choice.selected} /> {library[i].name}</label>
						<p class="hint">{library[i].description}</p>
						{#if choice.selected}
							<fieldset>
								<legend>Triggers (leave all unchecked for any trigger)</legend>
								{#each triggers as trigger (trigger.id)}
									<label><input type="checkbox" value={trigger.id} bind:group={choice.triggers} /> {trigger.label}</label>
								{/each}
							</fieldset>
							<label for="skill-repos-{choice.skillId}">Repository globs</label>
							<input id="skill-repos-{choice.skillId}" bind:value={choice.repos} placeholder="owner/*, another/repo" />
							<p class="hint">Comma-separated. Leave blank to include every repository and portal tasks.</p>
						{/if}
					</div>
				{/each}
				<button type="submit" disabled={busy}>Save skills</button>
			</form>
		{/if}
		<button type="button" class="ghost" disabled={busy} onclick={() => { editing = false; error = ''; }}>Cancel</button>
	{:else}
		<div class="row">
			<span class="muted">{agent.skills?.length ?? 0} assigned</span>
			<button type="button" class="ghost" disabled={busy} onclick={edit}>Edit skills</button>
		</div>
	{/if}
</div>
