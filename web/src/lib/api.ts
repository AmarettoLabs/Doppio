export interface SkillAssignment {
	skillId: string;
	triggers?: string[];
	repos?: string[];
}

export interface SkillSummary {
	id: string;
	name: string;
	description: string;
	hash: string;
	createdAt: string;
	updatedAt: string;
}

export interface Skill extends SkillSummary {
	files: Record<string, string>;
}

export interface AgentView {
	skills?: SkillAssignment[];
	id: string;
	name: string;
	persona: string;
	task: string;
	provider: string;
	model: string;
	apiBase?: string;
	hasApiToken: boolean;
	emails: string[];
	gitProvider?: string;
	gitBaseURL?: string;
	hasGitToken: boolean;
	gitLogin?: string;
	gitRepos: string[];
	ownerLogin?: string;
	peerLogins: string[];
	triggers: string[];
	pollSeconds: number;
	maxTurns: number;
	status: string;
	containerId?: string;
	error?: string;
	lastPollAt?: string;
	nextPollAt?: string;
	/** a task is running or about to be picked up */
	working: boolean;
	restartPending: boolean;
	engine: string;
	taskMinutes: number;
	maxReplyTokens: number;
	defaultMaxReplyTokens: number;
	/** how the Doppio loop calls tools: '' = detect, 'native', 'text' */
	toolCallMode: string;
	/** shared login the agent uses; empty = its own API token */
	accountId?: string;
	accountName?: string;
	createdAt: string;
	updatedAt: string;
}

export interface AgentPayload {
	name: string;
	persona: string;
	task: string;
	provider: string;
	model: string;
	apiBase: string;
	apiToken: string;
	emails: string[];
	gitProvider: string;
	gitBaseURL: string;
	gitToken: string;
	gitLogin: string;
	gitRepos: string[];
	ownerLogin: string;
	peerLogins: string[];
	triggers: string[];
	pollSeconds: number;
	maxTurns: number;
	engine: string;
	taskMinutes: number;
	/** 0 = the default for the agent's server */
	maxReplyTokens: number;
	/** '' = detect automatically, 'native' or 'text' */
	toolCallMode: string;
	/** shared account to use; empty = keep, 'none' = clear */
	accountId: string;
}

/** Reply caps when an agent sets none (keep in sync with the Go model). */
export const HOSTED_MAX_REPLY_TOKENS = 32768;
export const LOCAL_MAX_REPLY_TOKENS = 8192;

/** An engine that runs an agent's tasks; unavailable ones are listed but can't be picked yet. */
export interface EngineInfo {
	id: string;
	label: string;
	available: boolean;
	/** The engine's own model names, when they differ from the provider's. */
	models?: string[];
}

/** A kind of shared login (account). */
export interface AccountKindInfo {
	id: string;
	label: string;
	/** credential fields the account stores, e.g. ["apiToken"] */
	secretFields: string[];
	hint: string;
}

/** An account as the API returns it: secrets are never sent, only which fields are set. */
export interface AccountView {
	id: string;
	name: string;
	kind: string;
	kindLabel: string;
	/** the credential fields that are set */
	secretFields: string[];
	/** every field the kind needs is set */
	hasSecrets: boolean;
	notes?: string;
	/** names of the agents using this account */
	agents: string[];
	/** configured, missing, expired */
	status: string;
	createdAt: string;
	updatedAt: string;
}

export interface AccountPayload {
	name: string;
	kind: string;
	/** absent on update = keep the stored notes, "" clears them */
	notes?: string;
	/**
	 * Credential fields to write. Only the fields present are written: on
	 * update a missing field keeps its stored value (absent/nil also keeps all).
	 */
	secrets?: Record<string, string>;
}

/** A ChatGPT device-code login for a Codex account. */
export interface CodexLogin {
	/** none, waiting, done, failed, cancelled */
	state: string;
	/** while waiting: the page to open and the one-time code to enter there */
	url?: string;
	code?: string;
	error?: string;
	startedAt?: string;
}

/** Git activity an agent can respond to, in display order. */
export const TRIGGERS: { id: string; label: string; hint: string }[] = [
	{ id: 'review_requests', label: 'Review requests', hint: 'review the PR and comment with a verdict' },
	{ id: 'mentions', label: 'Mentions', hint: 'answer in a comment, no code changes' },
	{ id: 'assigned_issues', label: 'Assigned issues', hint: 'implement the issue and open a PR' },
	{ id: 'assigned_prs', label: 'Assigned PRs', hint: 'address the review feedback and push' }
];

export interface Task {
	id: string;
	agentId: string;
	kind: string;
	title: string;
	input: string;
	source?: string;
	status: string;
	output?: string;
	error?: string;
	createdAt: string;
	startedAt?: string;
	finishedAt?: string;
}

export interface AgentEvent {
	id: number;
	agentId: string;
	taskId?: string;
	ts: string;
	type: string;
	content: string;
}

export interface ProviderInfo {
	id: string;
	name: string;
	apiBase: string;
	models: string[];
}

export interface GitProviderInfo {
	id: string;
	name: string;
}

/**
 * Estimated server clock minus browser clock, in ms, from the Date header of
 * API responses. Countdowns to server timestamps add this to Date.now() so a
 * skewed browser clock doesn't make them end early or late.
 */
export const clock = { offsetMs: 0 };

export function serverNow(): number {
	return Date.now() + clock.offsetMs;
}

async function req<T>(path: string, init?: RequestInit): Promise<T> {
	const sent = Date.now();
	const r = await fetch(path, init);
	const date = r.headers.get('Date');
	if (date) {
		const server = Date.parse(date);
		// Date has 1s resolution (truncated): +500ms is the expected value.
		if (!Number.isNaN(server)) clock.offsetMs = server + 500 - (sent + Date.now()) / 2;
	}
	if (!r.ok) {
		let msg = `${r.status} ${r.statusText}`;
		try {
			const j = await r.json();
			if (j?.error) msg = j.error;
		} catch {
			/* ignore */
		}
		throw new Error(msg);
	}
	if (r.status === 204) return undefined as T;
	return r.json() as Promise<T>;
}

const json = (method: string) => (body: unknown) => ({
	method,
	headers: { 'Content-Type': 'application/json' },
	body: JSON.stringify(body)
});

/** One page of an agent's tasks, newest first; total counts them all. */
export interface TaskPage {
	tasks: Task[];
	total: number;
	limit: number;
	offset: number;
}

export const api = {
	skills: () => req<SkillSummary[]>('/api/skills'),
	skill: (id: string) => req<Skill>(`/api/skills/${id}`),
	createSkill: (files: Record<string, string>) => req<Skill>('/api/skills', json('POST')({ files })),
	uploadSkill: (archive: File) => {
		const body = new FormData();
		body.set('archive', archive);
		return req<Skill>('/api/skills', { method: 'POST', body });
	},
	updateSkill: (id: string, files: Record<string, string>) =>
		req<Skill>(`/api/skills/${id}`, json('PATCH')({ files })),
	deleteSkill: (id: string) => req<void>(`/api/skills/${id}`, { method: 'DELETE' }),
	setAgentSkills: (id: string, skills: SkillAssignment[]) =>
		req<void>(`/api/agents/${id}/skills`, json('PATCH')({ skills })),

	providers: () => req<{ llm: ProviderInfo[]; git: GitProviderInfo[]; engines: EngineInfo[] }>('/api/providers'),
	agents: () => req<AgentView[]>('/api/agents'),
	agent: (id: string) => req<AgentView>(`/api/agents/${id}`),
	createAgent: (a: AgentPayload) => req<AgentView>('/api/agents', json('POST')(a)),
	updateAgent: (id: string, a: AgentPayload) => req<AgentView>(`/api/agents/${id}`, json('PATCH')(a)),
	deleteAgent: (id: string) => req<{ deleted: string }>(`/api/agents/${id}`, { method: 'DELETE' }),
	action: (id: string, op: 'start' | 'stop' | 'restart') =>
		req<AgentView>(`/api/agents/${id}/${op}`, { method: 'POST' }),
	tasks: (id: string, offset = 0, limit = 5) =>
		req<TaskPage>(`/api/agents/${id}/tasks?offset=${offset}&limit=${limit}`),
	createTask: (id: string, input: string, title?: string) =>
		req<Task>(`/api/agents/${id}/tasks`, json('POST')({ input, title })),
	events: (id: string, since = 0) => req<AgentEvent[]>(`/api/agents/${id}/events?since=${since}`),
	// Events of one page of the agent's tasks (newest first), plus the loose
	// ones from that span.
	taskEvents: (id: string, offset: number, tasks: number) =>
		req<AgentEvent[]>(`/api/agents/${id}/events?tasks=${tasks}&offset=${offset}`),
	accountKinds: () => req<AccountKindInfo[]>('/api/account-kinds'),
	accounts: () => req<AccountView[]>('/api/accounts'),
	account: (id: string) => req<AccountView>(`/api/accounts/${id}`),
	createAccount: (a: AccountPayload) => req<AccountView>('/api/accounts', json('POST')(a)),
	updateAccount: (id: string, a: AccountPayload) => req<AccountView>(`/api/accounts/${id}`, json('PATCH')(a)),
	codexLoginStart: (id: string) => req<CodexLogin>(`/api/accounts/${id}/codex-login`, { method: 'POST' }),
	codexLogin: (id: string) => req<CodexLogin>(`/api/accounts/${id}/codex-login`),
	codexLoginCancel: (id: string) => req<CodexLogin>(`/api/accounts/${id}/codex-login`, { method: 'DELETE' }),
	deleteAccount: (id: string) => req<{ deleted: string } | { error: string; agents: string[] }>(`/api/accounts/${id}`, { method: 'DELETE' })
};

export function splitList(s: string): string[] {
	return s
		.split(',')
		.map((x) => x.trim())
		.filter((x) => x.length > 0);
}
