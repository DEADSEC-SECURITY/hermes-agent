import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'

import { useWorkflowHost, type WorkflowRequest } from './host'
import type { Step, StepConfig, WebhookBufferConfig } from './model'

interface ScheduleJob {
  id: string
  enabled: boolean
  schedule_display: string
  matches: boolean
}

interface TriggerSettingsProps {
  workflow: string
  step: Step
  profile: string
  connection: string
  stepSaved: boolean
  dirty: boolean
  busy: boolean
  request: WorkflowRequest
  change: (config: StepConfig) => void
}

/** Keep a saved cron expression in sync with its own job in Scheduled Jobs. */
function ScheduleTriggerSettings({
  workflow,
  step,
  profile,
  connection,
  stepSaved,
  dirty,
  busy,
  request,
  change
}: TriggerSettingsProps) {
  const path = `/${workflow}/schedule/${step.id}`
  const status = useQuery<ScheduleJob | null>({
    queryKey: ['workflows', connection, profile, 'schedule', workflow, step.id],
    enabled: stepSaved,
    queryFn: () => request(path),
    refetchOnWindowFocus: true
  })
  const { Button, Input, notify } = useWorkflowHost()
  const [applying, setApplying] = useState(false)
  const [error, setError] = useState('')
  const expression = step.config.schedule ?? ''
  const installed = status.data

  /** Apply only a saved schedule without replacing the linked job. */
  async function apply() {
    setApplying(true)
    setError('')
    try {
      await request(path, 'PUT')
      await status.refetch()
      notify('Schedule applied')
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : String(failure))
    } finally {
      setApplying(false)
    }
  }

  return (
    <section aria-label="Schedule trigger settings" className="workflows-panel">
      <label>
        Cron schedule
        <Input
          disabled={applying}
          onChange={event => change({ ...step.config, schedule: event.target.value })}
          placeholder="0 9 * * *"
          value={expression}
        />
      </label>
      {installed && (
        <small>
          In Scheduled Jobs · {installed.schedule_display} · {installed.enabled ? 'Enabled' : 'Paused'}
        </small>
      )}
      {(!stepSaved || dirty) && <small>Save the workflow to apply this schedule.</small>}
      {(error || status.error) && <p role="alert">{error || status.error?.message}</p>}
      <Button
        disabled={busy || applying || dirty || !stepSaved || !expression.trim() || installed?.matches}
        onClick={() => void apply()}
        type="button"
      >
        {installed ? 'Update schedule' : 'Apply schedule'}
      </Button>
    </section>
  )
}

const DEFAULT_BUFFER: WebhookBufferConfig = { window_seconds: 300, max_events: 100, reset_on_event: false }

/** Configure the durable buffer owned by this webhook trigger. */
function WebhookBufferSettings({
  buffer,
  change
}: {
  buffer?: WebhookBufferConfig
  change: (buffer?: WebhookBufferConfig) => void
}) {
  return (
    <fieldset className="workflows-buffer-settings">
      <legend>Batching</legend>
      <label className="workflows-toggle">
        <input
          checked={Boolean(buffer)}
          onChange={event => change(event.target.checked ? DEFAULT_BUFFER : undefined)}
          type="checkbox"
        />
        Buffer incoming events
      </label>
      {buffer && (
        <>
          <div className="workflows-buffer-fields">
            <label>
              Window (seconds)
              <input
                max={86400}
                min={1}
                onChange={event => change({ ...buffer, window_seconds: Number(event.target.value) })}
                type="number"
                value={buffer.window_seconds || ''}
              />
            </label>
            <label>
              Maximum events
              <input
                max={1000}
                min={1}
                onChange={event => change({ ...buffer, max_events: Number(event.target.value) })}
                type="number"
                value={buffer.max_events || ''}
              />
            </label>
          </div>
          <label className="workflows-toggle">
            <input
              checked={buffer.reset_on_event}
              onChange={event =>
                change({
                  ...buffer,
                  reset_on_event: event.target.checked,
                  max_wait_seconds: event.target.checked ? buffer.max_wait_seconds : undefined
                })
              }
              type="checkbox"
            />
            Reset window on each event
          </label>
          {buffer.reset_on_event && (
            <label>
              Maximum wait (seconds)
              <input
                max={86400}
                min={buffer.window_seconds}
                onChange={event =>
                  change({ ...buffer, max_wait_seconds: event.target.value ? Number(event.target.value) : undefined })
                }
                placeholder={String(Math.max(900, buffer.window_seconds))}
                type="number"
                value={buffer.max_wait_seconds ?? ''}
              />
            </label>
          )}
          <small>
            The workflow starts when the window closes or the limit is reached. Read the list from{' '}
            <code>payload.events</code>.
          </small>
        </>
      )}
    </fieldset>
  )
}

/** Name the signed route and choose how it starts this workflow entry. */
export function TriggerSettings(props: TriggerSettingsProps) {
  const { Input } = useWorkflowHost()
  const { workflow, step, profile, change } = props
  if (step.kind === 'schedule') {
    return <ScheduleTriggerSettings {...props} />
  }
  if (step.kind !== 'webhook') {
    return null
  }
  const route = step.config.route ?? ''
  const prefix = profile === 'default' ? '' : `/p/${profile}`
  return (
    <section aria-label="Webhook trigger settings" className="workflows-panel">
      <label>
        Webhook route
        <Input
          onChange={event => change({ ...step.config, route: event.target.value })}
          placeholder="intake"
          spellCheck={false}
          value={route}
        />
      </label>
      <small>Match the name of a signed gateway route configured for this workflow.</small>
      <WebhookBufferSettings
        buffer={step.config.buffer}
        change={buffer => {
          const config = { ...step.config }
          if (buffer) {
            config.buffer = buffer
          } else {
            delete config.buffer
          }
          change(config)
        }}
      />
      <dl>
        <dt>Workflow ID</dt>
        <dd>
          <code>{workflow}</code>
        </dd>
        <dt>Endpoint path</dt>
        <dd>
          <code>
            {prefix}/webhooks/{route || 'route'}
          </code>
        </dd>
      </dl>
    </section>
  )
}
