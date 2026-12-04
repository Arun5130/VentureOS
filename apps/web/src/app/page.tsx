"use client";

import { useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { api, checked, session, signIn, signUp, useLink } from "../lib/api";
import { Form, text } from "../components/ui";

export default function Home() {
  const router = useRouter();
  const [mode, setMode] = useState<"login" | "signup" | "reset">("login");
  const [token, setToken] = useState("");
  const [invite, setInvite] = useState(false);
  const [message, setMessage] = useState("");
  const initialLoad = useRef(false);
  async function openWorkspace() {
    const scope = await checked(await api.GET("/auth/workspace"));
    router.replace(scope.can_buy ? "/buyer" : "/supplier");
  }
  useEffect(() => {
    if (initialLoad.current) return;
    initialLoad.current = true;
    const query = new URLSearchParams(window.location.hash.slice(1));
    const supplied = query.get("token");
    if (supplied) {
      const kind = query.get("kind");
      setToken(supplied);
      setInvite(kind === "invite");
      setMode(kind === "reset" ? "reset" : "login");
      window.history.replaceState(null, "", window.location.pathname);
    } else {
      session().then((actor) => { if (actor?.tenant_id) return openWorkspace(); }).catch(() => {});
    }
  }, []);

  return <main className="entry">
    <div className="entry-aside">
      <div className="brand"><span className="mark">V</span> VentureOS</div>
      <div><h1>Procurement<br />workspace</h1><p>Inventory, supplier quotes and purchase orders.</p></div>
    </div>
    <section className="entry-main">
      <div className="entry-form">
        <h2>{mode === "reset" ? "Reset password" : mode === "signup" ? "Create your account" : "Sign in"}</h2>
        {invite && <p>Accept the workspace invitation with a new or existing account.</p>}
        {message && <p role="status">{message}</p>}
        <Form key={mode} label={mode === "reset" ? "Set password" : mode === "signup" ? "Create account" : "Sign in"} submit={async (values) => {
          const email = text(values, "email");
          const password = String(values.get("password") ?? "");
          if (mode === "reset") {
            await useLink({ kind: "reset", token, new_password: password });
            setToken(""); setMode("login"); setMessage("Password updated. Sign in with your new password.");
            return;
          }
          const display_name = text(values, "name");
          if (invite && mode === "signup") {
            const joined = await useLink({ kind: "invite", token, registration: { email, password, display_name } });
            if (!joined) throw Error("Invitation could not be accepted.");
            await signIn({ email, password, tenant_id: joined.tenant_id });
          } else if (mode === "signup") {
            const can_buy = values.get("buy") === "on";
            const can_supply = values.get("supply") === "on";
            if (!can_buy && !can_supply) throw Error("Choose at least one workspace to create.");
            await signUp({ email, password, display_name, can_buy, can_supply });
          } else {
            await signIn({ email, password });
            if (invite) {
              const joined = await useLink({ kind: "invite", token }, true);
              if (!joined) throw Error("Invitation could not be accepted.");
              await signIn({ email, password, tenant_id: joined.tenant_id });
            }
          }
          await openWorkspace();
        }}>
          {mode === "signup" && <label>Name<input name="name" autoComplete="name" required maxLength={120} /></label>}
          {mode !== "reset" && <label>Email<input name="email" type="email" autoComplete="username" required /></label>}
          <label>{mode === "reset" ? "New password" : "Password"}<input name="password" type="password" autoComplete={mode === "login" ? "current-password" : "new-password"} required minLength={mode === "login" ? 1 : 12} /></label>
          {mode === "signup" && !invite && <div className="inline">
            <label className="check"><input type="checkbox" name="buy" defaultChecked /> Buy</label>
            <label className="check"><input type="checkbox" name="supply" /> Supply</label>
          </div>}
        </Form>
        {mode !== "reset" && <button className="text-button" onClick={() => setMode(mode === "login" ? "signup" : "login")}>
          {mode === "login" ? "Create an account" : "Use an existing account"}
        </button>}
      </div>
    </section>
  </main>;
}
