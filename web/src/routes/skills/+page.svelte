<script lang="ts">
	import { onMount } from 'svelte';
	import { api, type SkillSummary } from '#lib/api';

	let skills = $state<SkillSummary[]>([]);
	let editing = $state<SkillSummary | null>(null);
	let markdown = $state('');
	let extraFiles = $state<{ path: string; content: string }[]>([]);
	let archive = $state<FileList>();
	let archiveInput = $state<HTMLInputElement>();
	let busy = $state(false);
	let error = $state('');

	async function load() {
		skills = await api.skills();
	}

	onMount(async () => {
		try {
			await load();
		} catch (e) {
			error = String(e instanceof Error ? e.message : e);
		}
	});

	function reset() {
		editing = null;
		markdown = '';
		extraFiles = [];
		if (archiveInput) archiveInput.value = '';
		archive = undefined;
	}

	async function change(action: () => Promise<void>) {
		busy = true;
		error = '';
		try {
			await action();
		} catch (e) {
			error = String(e instanceof Error ? e.message : e);
		} finally {
			busy = false;
		}
	}

	function edit(skill: SkillSummary) {
		change(async () => {
			const { files } = await api.skill(skill.id);
			reset();
			markdown = files['SKILL.md'];
			extraFiles = Object.entries(files)
				.filter(([path]) => path !== 'SKILL.md')
				.map(([path, content]) => ({ path, content }));
			editing = skill;
		});
	}

	function save() {
		change(async () => {
			const entries = [{ path: 'SKILL.md', content: markdown }, ...extraFiles];
			if (new Set(entries.map(({ path }) => path)).size !== entries.length) {
				throw new Error('File paths must be unique.');
			}
			const files = Object.fromEntries(entries.map(({ path, content }) => [path, content]));
			if (editing) await api.updateSkill(editing.id, files);
			else await api.createSkill(files);
			reset();
			await load();
		});
	}

	function upload() {
		const file = archive?.[0];
		if (!file) return;
		change(async () => {
			await api.uploadSkill(file);
			reset();
			await load();
		});
	}

	function remove(skill: SkillSummary) {
		if (!confirm(`Delete ${skill.name} and remove it from every agent?`)) return;
		change(async () => {
			await api.deleteSkill(skill.id);
			if (editing?.id === skill.id) reset();
			await load();
		});
	}
</script>

<h1>Skills</h1>
<p class="muted">Reusable instructions you can assign on each agent’s page.</p>
{#if error}<p class="err" role="alert">{error}</p>{/if}

<div class="panel">
	{#if skills.length === 0}
		<p class="muted">No skills yet.</p>
	{:else}
		<div class="table-wrap">
			<table class="tasks">
				<thead><tr><th>Name</th><th>Description</th><th>Version</th><th>Actions</th></tr></thead>
				<tbody>
					{#each skills as skill (skill.id)}
						<tr>
							<td>{skill.name}</td>
							<td>{skill.description}</td>
							<td><code>{skill.hash.slice(0, 8)}</code></td>
							<td class="nowrap">
								<button class="ghost" onclick={() => edit(skill)} disabled={busy}>Edit</button>
								<button class="danger" onclick={() => remove(skill)} disabled={busy}>Delete</button>
							</td>
						</tr>
					{/each}
				</tbody>
			</table>
		</div>
	{/if}
</div>

<h2>{editing ? `Edit ${editing.name}` : 'New skill'}</h2>
<div class="panel">
	<form onsubmit={(e) => { e.preventDefault(); save(); }}>
		<div class="field">
			<label for="skill-markdown">SKILL.md</label>
			<textarea id="skill-markdown" rows="10" bind:value={markdown} required
				placeholder={'---\nname: code-review\ndescription: Review pull requests.\n---\n\nReview instructions…'}></textarea>
		</div>
		{#each extraFiles as file, i}
			<div class="field">
				<label for="skill-path-{i}">File path</label>
				<input id="skill-path-{i}" bind:value={file.path} placeholder="references/checklist.md" required />
			</div>
			<div class="field">
				<label for="skill-content-{i}">File contents</label>
				<textarea id="skill-content-{i}" rows="5" bind:value={file.content}></textarea>
			</div>
			<button type="button" class="ghost" onclick={() => extraFiles.splice(i, 1)}>Remove file</button>
		{/each}
		<div class="row">
			<button type="submit" disabled={busy}>{editing ? 'Save changes' : 'Create skill'}</button>
			<button type="button" class="ghost" onclick={() => extraFiles.push({ path: '', content: '' })}>Add text file</button>
			{#if editing}<button type="button" class="ghost" onclick={reset} disabled={busy}>Cancel</button>{/if}
		</div>
	</form>
</div>

{#if !editing}
	<h2>Upload a skill</h2>
	<div class="panel">
		<form onsubmit={(e) => { e.preventDefault(); upload(); }}>
			<div class="field">
				<label for="skill-archive">Skill archive (.zip or .tar.gz)</label>
				<input id="skill-archive" type="file" accept=".zip,.tar.gz"
					bind:this={archiveInput} bind:files={archive} required />
			</div>
			<button type="submit" disabled={busy || !archive?.length}>Upload skill</button>
		</form>
	</div>
{/if}
