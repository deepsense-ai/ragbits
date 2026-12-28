#!/usr/bin/env node
/**
 * The `prepare` script of every published `@ragbits/*` package: builds `dist/`, which is not in git,
 * when npm installs the package straight from a commit of this repository.
 *
 * npm runs `prepare` for that, but also for every member on any install in a workspace holding these
 * packages: this one, a host app's, the copy `ragbits-ui build` stages from the `rb2` wheel. So it
 * acts only when npm is preparing a git dependency, and only on the package npm was started in.
 *
 * `_PACOTE_NO_PREPARE_` is internal to npm: pacote sets it on the install it runs inside the clone,
 * to break dependency cycles. Nothing documented tells that install from one a developer runs in the
 * package directory. If npm drops the variable, git installs arrive without `dist` again;
 * `git-install-smoke.mjs` catches that in CI.
 */
import { execSync } from 'node:child_process'
import { existsSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

if (!process.env._PACOTE_NO_PREPARE_ || process.env.INIT_CWD !== process.cwd()) process.exit(0)

const web = fileURLToPath(new URL('..', import.meta.url))
// npm hands its own options down as `npm_config_*`. These describe the install that is running, and
// would point the commands below at the wrong workspace or prefix.
const inherited = /^npm_config_(workspace|force|include|prefix|local_prefix)/i
const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => !inherited.test(key)))
const run = (command, cwd) => execSync(command, { cwd, env, stdio: 'inherit' })

// npm has already installed this workspace for a package inside it. An extension's UI lives outside.
// `--include=dev`: Vite is a dev dependency, which NODE_ENV=production or `--omit=dev` would skip.
if (!existsSync(`${web}/node_modules/vite`)) run('npm ci --ignore-scripts --include=dev --no-audit --no-fund', web)
run('npm run build')
