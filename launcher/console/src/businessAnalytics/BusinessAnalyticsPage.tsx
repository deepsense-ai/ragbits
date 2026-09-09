import { useState } from 'react'
import { allows, CONVERSATIONS_READ, type Permissions } from '../permissions'
import AnalyticsPage from './components/AnalyticsPage'

export function BusinessAnalyticsPage({
  projects,
  permissions,
}: {
  projects: string[]
  permissions?: Permissions
}) {
  const eligible = projects.filter((p) =>
    allows(permissions, CONVERSATIONS_READ, p),
  )
  const [selected, setSelected] = useState(
    () => new URLSearchParams(location.search).get('project') ?? '',
  )
  const project = eligible.includes(selected) ? selected : (eligible[0] ?? '')
  return (
    <main className="businessAnalyticsPage" style={{ minWidth: 0 }}>
      <header>
        <div>
          <h1>Business analytics</h1>
          <p>
            Historical HostApp chat plus ongoing Slack, scheduled-task and MCP
            activity. New chat usage is on Analytics.
          </p>
        </div>
      </header>
      <label>
        Project{' '}
        <select
          aria-label="Business analytics project"
          value={project}
          onChange={(e) => {
            if (
              document
                .querySelector('.businessAnalytics .analytics-layout-badge')
                ?.textContent?.includes('Unsaved') &&
              !confirm('Discard unsaved layout changes?')
            )
              return
            setSelected(e.target.value)
          }}
        >
          {eligible.map((p) => (
            <option key={p}>{p}</option>
          ))}
        </select>
      </label>
      {project ? (
        <AnalyticsPage
          key={project}
          project={project}
          canWrite={allows(permissions, 'analytics.layouts.write', project)}
        />
      ) : (
        <p>No projects with conversation access.</p>
      )}
    </main>
  )
}
