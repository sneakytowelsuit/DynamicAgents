import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import App from './App'
import { MockAuthShell, OidcShell } from './auth'
import { config } from './config'
import './styles.css'

const Shell = config.mock ? MockAuthShell : OidcShell
createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <Shell>
      <App />
    </Shell>
  </StrictMode>,
)
