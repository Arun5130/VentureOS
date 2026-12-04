import type { Metadata } from "next";
import "./styles.css";

export const metadata: Metadata = { title: "VentureOS", description: "Buyer and supplier procurement workspace" };
export default function Layout({ children }: { children: React.ReactNode }) {
  return <html lang="en"><body>{children}</body></html>;
}
