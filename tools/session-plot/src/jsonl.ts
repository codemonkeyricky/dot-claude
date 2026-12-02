import { closeSync, openSync, readSync } from "node:fs";

export type Obj = Record<string, any>;

export function parseLine(line: string): Obj | null {
  const s = line.trim();
  if (!s) return null;
  try {
    const v: unknown = JSON.parse(s);
    return v !== null && typeof v === "object" && !Array.isArray(v) ? (v as Obj) : null;
  } catch {
    return null;
  }
}

export function num(v: unknown): number {
  return typeof v === "number" && Number.isFinite(v) ? v : 0;
}

// Reads only enough of the file to get the first n lines (for fast listing).
export function readHeadLines(file: string, n: number): string[] {
  const fd = openSync(file, "r");
  try {
    const chunks: Buffer[] = [];
    let pos = 0;
    let newlines = 0;
    for (;;) {
      const buf = Buffer.alloc(256 * 1024);
      const got = readSync(fd, buf, 0, buf.length, pos);
      if (got === 0) break;
      chunks.push(buf.subarray(0, got));
      pos += got;
      for (let i = 0; i < got; i++) if (buf[i] === 10) newlines++;
      if (newlines >= n) break;
    }
    return Buffer.concat(chunks).toString("utf8").split("\n").slice(0, n);
  } finally {
    closeSync(fd);
  }
}
