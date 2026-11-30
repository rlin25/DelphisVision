import type { Metadata } from "next";
import type { ReactNode } from "react";
import "../../design/tokens.css";
import "./globals.css";

export const metadata: Metadata = {
  title: "Delphi's Vision",
  description: "A live decision observatory.",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
