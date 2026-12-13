import { useState, type FormEvent } from 'react'
import { api } from '../api'
import { ErrorNotice } from '../ui'

export function Login({ onSignedIn }: { onSignedIn: () => void }) {
  const [passphrase, setPassphrase] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    if (!passphrase || busy) return
    setBusy(true)
    setError(null)
    try {
      await api.login(passphrase)
      onSignedIn()
    } catch (err) {
      setError(err)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="login">
      <form onSubmit={submit}>
        <h1>
          <span className="marker">GigaMind</span>
        </h1>
        <p className="lede">Your memory, saved chats and vault. Sign in with your passphrase.</p>
        <label className="field">
          Passphrase
          <input
            className="input"
            type="password"
            autoComplete="current-password"
            autoFocus
            value={passphrase}
            onChange={(e) => setPassphrase(e.target.value)}
          />
        </label>
        <ErrorNotice error={error} />
        <button className="btn primary" type="submit" disabled={!passphrase || busy}>
          {busy ? 'Signing in…' : 'Sign in'}
        </button>
      </form>
    </div>
  )
}
