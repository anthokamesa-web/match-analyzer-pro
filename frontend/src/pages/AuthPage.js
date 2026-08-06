import { useState } from "react";
import { useNavigate, Link, useSearchParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { useAuth } from "../context/AuthContext";
import DesignModeToggle from "../components/terminal/DesignModeToggle";
import { Input } from "../components/ui/input";
import { Button } from "../components/ui/button";
import { Label } from "../components/ui/label";
import { toast } from "sonner";
import { LogIn, UserPlus } from "lucide-react";

const AuthPage = () => {
  const [searchParams] = useSearchParams();
  const initialMode = searchParams.get("mode") === "register" ? "register" : "login";
  const [mode, setMode] = useState(initialMode);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const { login, register } = useAuth();
  const navigate = useNavigate();
  const { t } = useTranslation();
  // Honor `?next=<path>` deep-link redirects (set by protected-page guards
  // like /account/betslips).  Falls back to /account.
  const nextPath = (() => {
    const raw = searchParams.get("next") || "";
    // Defensive: only allow same-origin relative paths.
    return raw.startsWith("/") && !raw.startsWith("//") ? raw : "/account";
  })();

  const submit = async (e) => {
    e.preventDefault();
    // Login accepts any non-empty password (server validates the lockout
    // counter); register applies the new ≥10-char policy.
    const minLen = mode === "register" ? 10 : 1;
    if (!email || password.length < minLen) {
      toast.error(mode === "register" ? t("auth.passwordMin") : "Enter your password");
      return;
    }
    setBusy(true);
    try {
      if (mode === "login") {
        await login(email, password);
        toast.success(t("auth.welcomeToast"));
      } else {
        await register(email, password);
        toast.success(t("auth.accountCreatedToast"));
      }
      navigate(nextPath);
    } catch (err) {
      const msg = err?.response?.data?.detail || err.message || t("auth.authFailed");
      toast.error(typeof msg === "string" ? msg : t("auth.authFailed"));
    } finally { setBusy(false); }
  };

  return (
    <div className="min-h-screen bg-background text-foreground flex items-center justify-center px-4">
      {/* Floating design-mode toggle so users can switch to 2.0 from auth too */}
      <div className="fixed top-4 right-4 z-50">
        <DesignModeToggle />
      </div>
      <div className="w-full max-w-md nd-card p-8 nd-fade-up">
        <Link to="/" className="inline-flex items-center gap-2.5 mb-8" data-testid="auth-logo-link">
          <img
            src="/ndakubet-logo.jpg"
            alt="NDAKUBET"
            className="h-12 w-12 rounded-xl object-cover"
          />
          <div className="leading-tight">
            <div className="font-display font-bold text-lg tracking-tight">NDAKUBET</div>
            <div className="text-[10px] uppercase tracking-[0.16em] text-muted-foreground font-medium -mt-0.5">
              {t("auth.secureSignIn")}
            </div>
          </div>
        </Link>

        <h1 className="font-display text-3xl font-bold tracking-[-0.03em] mb-2">
          {mode === "login" ? t("auth.welcomeBack") : t("auth.createAnAccount")}
        </h1>
        <p className="text-sm text-muted-foreground mb-6">
          {mode === "login" ? t("auth.subtitleLogin") : t("auth.subtitleRegister")}
        </p>

        <div
          className="inline-flex items-center gap-1 p-1 rounded-full border border-border bg-card mb-6"
          data-testid="auth-tabs"
        >
          <button
            type="button"
            onClick={() => setMode("login")}
            data-testid="auth-tab-login"
            className={`h-8 px-4 rounded-full text-xs font-semibold transition-colors ${
              mode === "login" ? "bg-foreground text-background" : "text-muted-foreground hover:text-foreground"
            }`}
          >
            {t("common.login")}
          </button>
          <button
            type="button"
            onClick={() => setMode("register")}
            data-testid="auth-tab-register"
            className={`h-8 px-4 rounded-full text-xs font-semibold transition-colors ${
              mode === "register" ? "bg-foreground text-background" : "text-muted-foreground hover:text-foreground"
            }`}
          >
            {t("common.register")}
          </button>
        </div>

        <form onSubmit={submit} className="space-y-4" data-testid="auth-form">
          <div>
            <Label htmlFor="email" className="text-muted-foreground text-xs uppercase tracking-[0.12em] font-semibold">
              {t("auth.email")}
            </Label>
            <Input
              id="email"
              type="email"
              data-testid="auth-email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="you@email.com"
              required
              className="mt-1.5 bg-subtle border-border h-11 rounded-xl"
            />
          </div>
          <div>
            <Label htmlFor="password" className="text-muted-foreground text-xs uppercase tracking-[0.12em] font-semibold">
              {t("auth.password")}
            </Label>
            <Input
              id="password"
              type="password"
              data-testid="auth-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder={mode === "register" ? "min. 10 chars · letter + digit" : "your password"}
              required
              className="mt-1.5 bg-subtle border-border h-11 rounded-xl"
            />
          </div>
          <Button
            type="submit"
            disabled={busy}
            data-testid="auth-submit"
            className="w-full h-11 rounded-full bg-primary text-primary-foreground hover:bg-primary/90 font-semibold"
          >
            {mode === "login" ? <LogIn className="w-4 h-4 mr-2" /> : <UserPlus className="w-4 h-4 mr-2" />}
            {busy ? t("common.loading") : mode === "login" ? t("auth.loginCta") : t("auth.registerCta")}
          </Button>
        </form>

        <p className="text-center text-xs text-muted-foreground mt-6">
          <Link to="/" className="underline underline-offset-2 hover:text-foreground" data-testid="auth-back-home">
            {t("auth.backToPredictions")}
          </Link>
        </p>
      </div>
    </div>
  );
};

export default AuthPage;
