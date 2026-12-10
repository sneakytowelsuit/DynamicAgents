import type { ReactNode } from 'react'
import type { Me } from '../api/types'

export function Header({ me, onLogout, children }: { me: Me | null; onLogout: () => void; children?: ReactNode }) {
  return (
    <header className="header">
      <strong className="brand">hollow</strong>
      <div className="spacer" />
      {children}
      {me && (
        <>
          <span className="user">{me.name ?? me.subject}</span>
          {me.level && <span className="badge level" title="Job level">{me.level}</span>}
          <ul className="chips" aria-label="Roles">
            {me.roles.map((r) => (
              <li key={r} className="chip">{r}</li>
            ))}
          </ul>
        </>
      )}
      <button onClick={onLogout}>Log out</button>
    </header>
  )
}
