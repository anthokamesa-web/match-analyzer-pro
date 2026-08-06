import { Link } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { LanguageSwitcher } from "./LanguageSwitcher";
import { BUILD_VERSION, BUILD_SHA, BUILD_TIME_ISO } from "../lib/buildInfo";

/**
 * Site-wide footer rendered below every page.
 * Holds the language switcher (twin to the one in the top-nav), tagline,
 * quick links, and the responsible-gambling notice.
 */
export const Footer = () => {
  const { t } = useTranslation();
  const year = new Date().getFullYear();

  return (
    <footer
      className="border-t border-border bg-card/40 mt-16"
      data-testid="site-footer"
    >
      <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-10 grid grid-cols-1 md:grid-cols-4 gap-8">
        <div className="md:col-span-2 space-y-4">
          <div className="flex items-center gap-2.5">
            <img
              src="/ndakubet-logo.jpg"
              alt="NDAKUBET"
              className="h-9 w-9 rounded-xl object-cover"
            />
            <div>
              <div className="font-display font-bold tracking-tight text-base">
                NDAKUBET
              </div>
              <div className="text-[10px] uppercase tracking-[0.16em] text-muted-foreground -mt-0.5">
                AI Football Intel
              </div>
            </div>
          </div>
          <p className="text-sm text-muted-foreground max-w-md leading-relaxed">
            {t("footer.tagline")}
          </p>
          <p className="text-xs text-muted-foreground/80 max-w-md leading-relaxed">
            {t("footer.responsible")}
          </p>
        </div>

        <div>
          <div className="text-xs uppercase tracking-wider font-semibold text-muted-foreground mb-3">
            {t("nav.dailySlips") /* reusing "Daily Slips" header — generic */}
          </div>
          <ul className="space-y-2 text-sm">
            <li>
              <Link to="/" className="hover:text-primary transition-colors" data-testid="footer-link-predictions">
                {t("footer.links.predictions")}
              </Link>
            </li>
            <li>
              <Link to="/tournaments" className="hover:text-primary transition-colors" data-testid="footer-link-tournaments">
                {t("footer.links.tournaments")}
              </Link>
            </li>
            <li>
              <Link to="/history" className="hover:text-primary transition-colors" data-testid="footer-link-history">
                {t("footer.links.history")}
              </Link>
            </li>
            <li>
              <Link to="/accuracy" className="hover:text-primary transition-colors" data-testid="footer-link-accuracy">
                {t("footer.links.accuracy")}
              </Link>
            </li>
            <li>
              <Link to="/account" className="hover:text-primary transition-colors" data-testid="footer-link-account">
                {t("footer.links.account")}
              </Link>
            </li>
            <li>
              <Link to="/privacy" className="hover:text-primary transition-colors" data-testid="footer-link-privacy">
                Privacy Policy
              </Link>
            </li>
          </ul>
        </div>

        <div>
          <div className="text-xs uppercase tracking-wider font-semibold text-muted-foreground mb-3">
            {t("language.label")}
          </div>
          <LanguageSwitcher />
        </div>
      </div>

      <div className="border-t border-border">
        <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-4 flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
          <span>© {year} NDAKUBET. {t("footer.rights")}</span>
          <div className="flex items-center gap-3">
            <span>{t("common.responsibleGambling")}</span>
            <span
              className="font-mono text-[10px] tracking-tight text-muted-foreground/60 hover:text-muted-foreground transition-colors cursor-help"
              data-testid="footer-build-version"
              title={`Build ${BUILD_VERSION}${BUILD_SHA ? ` · ${BUILD_SHA}` : ""}\nDeployed ${BUILD_TIME_ISO}\n\nTip: the version is the UTC time this bundle was compiled.\nMatching git SHAs between preview and prod = same code.`}
            >
              {BUILD_VERSION}{BUILD_SHA ? ` · ${BUILD_SHA}` : ""}
            </span>
          </div>
        </div>
      </div>
    </footer>
  );
};

export default Footer;
