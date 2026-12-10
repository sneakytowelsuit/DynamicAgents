import { describe, expect, it } from 'vitest'
import type { Notification } from '../api/types'
import { markRead, targetOf, unreadOf, upsertNotification } from './notifications'

const n = (id: string, extra: Partial<Notification> = {}): Notification => ({
  id,
  type: 'reminder',
  data: {},
  created_at: 1,
  read_at: null,
  resolved_at: null,
  session_id: null,
  approval_id: 'a1',
  skill: 'deploy',
  gate: 'g',
  summary: null,
  remind_at: 5,
  ...extra,
})

describe('notification state', () => {
  it('adds, de-duplicates by id, and drops resolved ones', () => {
    let list = upsertNotification([], n('1'))
    list = upsertNotification(list, n('2'))
    list = upsertNotification(list, n('1')) // the backlog replays on reconnect
    expect(list.map((x) => x.id)).toEqual(['1', '2'])
    list = upsertNotification(list, n('1', { resolved_at: 9 }))
    expect(list.map((x) => x.id)).toEqual(['2'])
  })

  it('a replayed push never un-reads something already read locally', () => {
    let list = markRead([n('1')], ['1'], 7)
    list = upsertNotification(list, n('1'))
    expect(list[0]?.read_at).toBe(7)
    expect(unreadOf(list)).toEqual([])
  })

  it('marks some or all read', () => {
    const list = [n('1'), n('2'), n('3')]
    expect(unreadOf(markRead(list, ['2'], 4)).map((x) => x.id)).toEqual(['1', '3'])
    expect(unreadOf(markRead(list, undefined, 4))).toEqual([])
  })

  it('deep-links: waiting sessions open the session, everything else the approvals inbox', () => {
    expect(targetOf(n('1', { type: 'waiting_for_user', session_id: 's9' }))).toEqual({ kind: 'session', id: 's9' })
    expect(targetOf(n('2'))).toEqual({ kind: 'approvals' })
    expect(targetOf(n('3', { type: 'skill_update', approval_id: 'a3' }))).toEqual({ kind: 'approvals' })
    expect(targetOf(n('3', { type: 'waiting_for_user', session_id: null }))).toEqual({ kind: 'approvals' })
  })
})
