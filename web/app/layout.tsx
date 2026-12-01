import type { Metadata } from "next";
import { Fraunces, Instrument_Sans } from "next/font/google";
import type { ReactNode } from "react";
import "../../design/tokens.css";
import "./globals.css";

// DESIGN-BRIEF rule 3: Fraunces for the wordmark, decision titles and quotes; Instrument Sans for
// everything else. Self-hosted by next/font with font-display: swap; globals.css plugs the
// variables into --dv-font-display / --dv-font-body ahead of the Georgia / system-ui fallbacks.
const fraunces = Fraunces({
  subsets: ["latin"],
  style: ["normal", "italic"],
  axes: ["opsz"],
  display: "swap",
  variable: "--font-fraunces",
});

const instrument = Instrument_Sans({
  subsets: ["latin"],
  display: "swap",
  variable: "--font-instrument",
});

export const metadata: Metadata = {
  title: "Delphi's Vision",
  description: "A live decision observatory.",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en" className={`${fraunces.variable} ${instrument.variable}`}>
      <body>{children}</body>
    </html>
  );
}
