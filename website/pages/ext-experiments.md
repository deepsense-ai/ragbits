---
title: experiments
head_title: experiments · ragbits v2 extensions
eyebrow: Extension
lede: A/B tests from the console: split a base agent's new conversations across variant agents for a segment of users, and compare the variants in Analytics.
meta:
  - Package <code>rb2-experiments</code>
  - Shows up in the console
---

## Use case {#use-case}

**Try a new prompt on a tenth of the users.** Acme has a rewritten Helpdesk agent. Before it replaces the old one, the team wants ten percent of support staff to get it for a week, and to compare cost and quality.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. Both versions are registered as agents in the same server. An operator saves an experiment that names `helpdesk` as the base agent and the two versions as variants, then starts it. From then on a new conversation that would have gone to `helpdesk` goes to the enrolled person's variant. Nobody in the chat sees a difference, and nothing is deployed.

## Set it up {#set-it-up}

```bash
uv add rb2-experiments
```

The extension works as installed. It has no options, and nothing changes for anyone until an operator saves an experiment and starts it. Each variant is an agent the server already registers, so register the versions you want to compare:

```python title="server.py"
@app.agent(name="helpdesk")
async def helpdesk(user_input, agui_history, agent_history, user_context, settings): ...


@app.agent(name="helpdesk-v2")
async def helpdesk_v2(user_input, agui_history, agent_history, user_context, settings): ...
```

Then open **Experiments** in the console and create one:

| Field | What it holds |
| --- | --- |
| Base agent | The agent whose new conversations are split, for example `helpdesk`. One experiment may run per base agent. |
| Variants | Two to ten. Each has an id, a registered agent and a weight from 0 to 100. The base agent can be one of them, as the control. |
| Segment | Who is enrolled. See the table under [Options](#options). |
| Status | `draft`, `running` or `stopped`. Only a running experiment assigns anyone. |

## What people see {#what-people-see}

- **In the chat:** nothing. An enrolled person's new conversation is answered by their variant's agent.
- **In the console:** the Experiments page lists each experiment with its status and, per variant, how many users were assigned and how many conversations were pinned.
- **In Analytics:** three datasets, when `rb2-analytics` is installed.

| Dataset | One row per |
| --- | --- |
| `experiments.assignments` | Enrolled user of an experiment: the variant, how they were enrolled and when. |
| `experiments.conversations` | Pinned conversation: variant, agent, turns, failures, tokens and spend. |
| `experiments.scores` | Online evaluation score of a pinned conversation, from [evaluations](ext-evaluations.html). |

To compare variants on quality, save an online evaluation definition with the metrics you care about and read `experiments.scores`. The numbers describe what happened. The extension does not test for statistical significance.

## Options {#options}

The factory takes none. Everything is in the experiment an operator saves. Its segment decides who is enrolled:

| Segment field | Default | What it does |
| --- | --- | --- |
| `members` | empty | Users pinned to a named variant, such as `{"ada": "b"}`. A pin always wins. |
| `users` | empty | Users who are always enrolled, whatever the criteria and the sample say. |
| `roles` | empty | Enrol people who hold any of these roles. |
| `user_properties` | empty | Enrol people whose directory record matches every listed value exactly, each at a dot path. |
| `traffic_percent` | `100` | A stable sample of the people the criteria admit. |

When only `users` is given, nobody else is enrolled. With no criteria at all, everyone is eligible and `traffic_percent` samples them.

## How it works {#how-it-works}

- **Assignment.** The extension fills the core's agent-assignment policy slot. The server asks it once per new conversation. If the conversation would go to a base agent with a running experiment and the person is enrolled, it is pinned to their variant's agent.
- **A person stays in their variant.** The variant is drawn once per user from a stable hash, by weight, and stored. Changing weights only affects people who have not been drawn yet. Removing a variant, or pinning a member to another, can move someone.
- **Existing conversations never move.** A conversation is pinned to its agent at first contact. Enrolment is checked again on each new conversation, so removing someone from the segment or stopping the experiment takes effect on their next one.
- **Who is never enrolled.** Anonymous principals and service accounts.
- **Routes.** Five routes under `/api/console/experiments` list, create, update, delete and summarise experiments. They answer only tokens minted by the launcher. Reading needs the console permission `admin:experiments:read`; saving and deleting need `admin:experiments:manage`.
- **Storage and erasure.** Definitions, assignments (one per tenant and user) and exposures (one per pinned conversation) are stored. Erasing a conversation removes its exposure. Erasing a tenant removes its assignments and exposures. Deleting an experiment removes all three; stop it instead to keep its results.
- **What an operator can switch.** List it as `behind_feature_flag(experiments())` in `app.configure([...])` and an operator can switch it from the Plugins page. Off, no new conversation is reassigned and the request's own choice of agent stands.

## Related {#related}

- [Analytics datasets](analytics-datasets.html): how an extension provides datasets like these.
- [analytics](ext-analytics.html): where the three datasets are read.
- [evaluations](ext-evaluations.html): online definitions score the pinned conversations.
- [simulations](ext-simulations.html): rehearse a new agent with simulated users before real ones.
- [Setting up an agent](agents.html): registering more than one agent in a server.
- [Extension reference](extension-reference.html#policy-slots): the policy slots, including agent assignment.
- Source: [`extensions/rb2-experiments`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-experiments).

<div class="next" data-ext-next></div>
