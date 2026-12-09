import type { Metadata, Viewport } from "next";
import { headers } from "next/headers";
import "./fonts/geist";
import "./globals.css";
import { ThemeProvider } from "@/lib/ThemeProvider";
import { themeScript } from "@/lib/theme-script";
import NotificationToast from "@/components/NotificationToast";
import AuthGuard from "@/components/AuthGuard";
import BackupPoller from "@/components/BackupPoller";
import RestorePoller from "@/components/RestorePoller";
import { ViewportDensityProvider } from "@/components/ViewportDensityProvider";

export const metadata: Metadata = {
  title: "Nojoin",
  description: "Self-hosted meeting intelligence platform",
  icons: {
    icon: '/favicon.ico',
    apple: '/assets/app-icons/apple-touch-icon.png',
  },
};

export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
  viewportFit: "cover",
  // The browser's own chrome, such as an installed app's title bar or a
  // phone's address bar, continues the app's: --rail-bg in tokens.css, for the
  // system's light or dark setting. public/manifest.webmanifest uses the light one.
  themeColor: [
    { media: "(prefers-color-scheme: light)", color: "#f7f2e9" },
    { media: "(prefers-color-scheme: dark)", color: "#242424" },
  ],
};

export default async function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  const nonce = (await headers()).get("x-nonce") ?? undefined;
  return (
    <html lang="en" suppressHydrationWarning>
      <head>
        <script nonce={nonce} dangerouslySetInnerHTML={{ __html: themeScript }} />
        {/* Linked here, not through metadata.manifest, so that the browser
            sends cookies with the request: Next adds crossOrigin only on
            Vercel previews. Behind a proxy with its own sign-in, such as
            Cloudflare Access, a request without them gets the sign-in page,
            and the browser never offers to install the app. */}
        <link rel="manifest" href="/manifest.webmanifest" crossOrigin="use-credentials" />
      </head>
      <body
        className="antialiased bg-background text-foreground overflow-hidden"
      >
        <ThemeProvider>
          <ViewportDensityProvider>
            <AuthGuard>
              {children}
            </AuthGuard>
            <NotificationToast />
            <BackupPoller />
            <RestorePoller />
          </ViewportDensityProvider>
        </ThemeProvider>
      </body>
    </html>
  );
}
