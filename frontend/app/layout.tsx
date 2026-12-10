import './globals.css';
import type { Metadata } from 'next';
export const metadata: Metadata = { title: 'MentorSpace', description: 'One-on-one mentoring, in real time.' };
export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) { return <html lang="en"><body>{children}</body></html>; }
