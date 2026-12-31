import path from "node:path";
import zlib from "node:zlib";

const EOCD_SIG = 0x06054b50;
const CD_SIG = 0x02014b50;
const LFH_SIG = 0x04034b50;
const S_IFMT = 0xf000;
const S_IFREG = 0x8000;
const S_IFDIR = 0x4000;

function dosTimestamp(date = new Date()) {
  const year = Math.max(1980, date.getUTCFullYear());
  const dosTime =
    ((date.getUTCHours() & 0x1f) << 11) |
    ((date.getUTCMinutes() & 0x3f) << 5) |
    (Math.floor(date.getUTCSeconds() / 2) & 0x1f);
  const dosDate =
    (((year - 1980) & 0x7f) << 9) |
    (((date.getUTCMonth() + 1) & 0x0f) << 5) |
    (date.getUTCDate() & 0x1f);
  return { dosTime, dosDate };
}

export function buildZipBuffer(entries) {
  const { dosTime, dosDate } = dosTimestamp();
  const localParts = [];
  const centralParts = [];
  let offset = 0;

  for (const entry of entries) {
    const nameBuf = Buffer.from(entry.name.replace(/\\/g, "/"), "utf8");
    const raw = Buffer.isBuffer(entry.data) ? entry.data : Buffer.from(entry.data);
    const crc = zlib.crc32(raw) >>> 0;
    const compressed = zlib.deflateRawSync(raw, { level: 6 });

    const local = Buffer.alloc(30);
    local.writeUInt32LE(LFH_SIG, 0);
    local.writeUInt16LE(20, 4);
    local.writeUInt16LE(0x0800, 6);
    local.writeUInt16LE(8, 8);
    local.writeUInt16LE(dosTime, 10);
    local.writeUInt16LE(dosDate, 12);
    local.writeUInt32LE(crc, 14);
    local.writeUInt32LE(compressed.length, 18);
    local.writeUInt32LE(raw.length, 22);
    local.writeUInt16LE(nameBuf.length, 26);
    local.writeUInt16LE(0, 28);
    localParts.push(local, nameBuf, compressed);

    const central = Buffer.alloc(46);
    central.writeUInt32LE(CD_SIG, 0);
    central.writeUInt16LE(20, 4);
    central.writeUInt16LE(20, 6);
    central.writeUInt16LE(0x0800, 8);
    central.writeUInt16LE(8, 10);
    central.writeUInt16LE(dosTime, 12);
    central.writeUInt16LE(dosDate, 14);
    central.writeUInt32LE(crc, 16);
    central.writeUInt32LE(compressed.length, 20);
    central.writeUInt32LE(raw.length, 24);
    central.writeUInt16LE(nameBuf.length, 28);
    central.writeUInt16LE(0, 30);
    central.writeUInt16LE(0, 32);
    central.writeUInt16LE(0, 34);
    central.writeUInt16LE(0, 36);
    central.writeUInt32LE((0o100644 << 16) >>> 0, 38);
    central.writeUInt32LE(offset, 42);
    centralParts.push(central, nameBuf);

    offset += local.length + nameBuf.length + compressed.length;
  }

  const cdBuf = Buffer.concat(centralParts);
  const eocd = Buffer.alloc(22);
  eocd.writeUInt32LE(EOCD_SIG, 0);
  eocd.writeUInt16LE(0, 4);
  eocd.writeUInt16LE(0, 6);
  eocd.writeUInt16LE(entries.length, 8);
  eocd.writeUInt16LE(entries.length, 10);
  eocd.writeUInt32LE(cdBuf.length, 12);
  eocd.writeUInt32LE(offset, 16);
  eocd.writeUInt16LE(0, 20);

  return Buffer.concat([...localParts, cdBuf, eocd]);
}

function findEocdOffset(buf) {
  const minOffset = Math.max(0, buf.length - 65_557);
  for (let i = buf.length - 22; i >= minOffset; i -= 1) {
    if (buf.readUInt32LE(i) !== EOCD_SIG) {
      continue;
    }
    const commentLen = buf.readUInt16LE(i + 20);
    if (i + 22 + commentLen !== buf.length) {
      continue;
    }
    const cdSize = buf.readUInt32LE(i + 12);
    const cdOffset = buf.readUInt32LE(i + 16);
    if (cdOffset + cdSize === i && (cdSize === 0 || buf.readUInt32LE(cdOffset) === CD_SIG)) {
      return i;
    }
  }
  throw new Error("Invalid ZIP archive: end of central directory not found.");
}

export function isUnsafeZipName(entryName) {
  if (!entryName || entryName.includes("\0")) {
    return true;
  }
  const normalized = entryName.replace(/\\/g, "/");
  if (normalized.startsWith("/") || /^[A-Za-z]:/.test(normalized)) {
    return true;
  }
  const posixNorm = path.posix.normalize(normalized);
  if (posixNorm === "." || posixNorm === "./") {
    return true;
  }
  const parts = posixNorm.split("/");
  return parts.includes("..");
}

function validateCentralMode(name, extAttr) {
  const mode = (extAttr >>> 16) & S_IFMT;
  if (mode !== 0 && mode !== S_IFREG && mode !== S_IFDIR) {
    throw new Error(`ZIP special/symlink entry rejected: ${name}`);
  }
}

function parseCentralEntry(buf, cursor) {
  if (cursor + 46 > buf.length || buf.readUInt32LE(cursor) !== CD_SIG) {
    throw new Error("Invalid ZIP archive: corrupt central directory entry.");
  }
  const flags = buf.readUInt16LE(cursor + 8);
  const method = buf.readUInt16LE(cursor + 10);
  const crc = buf.readUInt32LE(cursor + 16);
  const compSize = buf.readUInt32LE(cursor + 20);
  const uncompSize = buf.readUInt32LE(cursor + 24);
  const nameLen = buf.readUInt16LE(cursor + 28);
  const extraLen = buf.readUInt16LE(cursor + 30);
  const commentLen = buf.readUInt16LE(cursor + 32);
  const extAttr = buf.readUInt32LE(cursor + 38);
  const localOffset = buf.readUInt32LE(cursor + 42);
  if (cursor + 46 + nameLen > buf.length) {
    throw new Error("Invalid ZIP archive: truncated entry name.");
  }
  const name = buf.subarray(cursor + 46, cursor + 46 + nameLen).toString("utf8");
  if (isUnsafeZipName(name)) {
    throw new Error(`Unsafe ZIP entry path rejected: ${name}`);
  }
  validateCentralMode(name, extAttr);
  if ((flags & 0x01) !== 0) {
    throw new Error(`Encrypted ZIP entry rejected: ${name}`);
  }
  return {
    entry: { name, method, crc, compSize, uncompSize, localOffset },
    nextCursor: cursor + 46 + nameLen + extraLen + commentLen,
  };
}

function parseCentralEntries(buf) {
  const eocd = findEocdOffset(buf);
  const total = buf.readUInt16LE(eocd + 10);
  const cdOffset = buf.readUInt32LE(eocd + 16);
  const entries = [];
  let cursor = cdOffset;
  for (let i = 0; i < total; i += 1) {
    const parsed = parseCentralEntry(buf, cursor);
    entries.push(parsed.entry);
    cursor = parsed.nextCursor;
  }
  return entries;
}

function readLocalEntryData(zipBuffer, entry, maxBytes) {
  const offset = entry.localOffset;
  if (offset + 30 > zipBuffer.length || zipBuffer.readUInt32LE(offset) !== LFH_SIG) {
    throw new Error("Invalid ZIP archive: corrupt local file header.");
  }
  const localFlags = zipBuffer.readUInt16LE(offset + 6);
  const localMethod = zipBuffer.readUInt16LE(offset + 8);
  const localCrc = zipBuffer.readUInt32LE(offset + 14);
  const nameLen = zipBuffer.readUInt16LE(offset + 26);
  const extraLen = zipBuffer.readUInt16LE(offset + 28);
  if ((localFlags & 0x01) !== 0) {
    throw new Error(`Encrypted ZIP local header rejected: ${entry.name}`);
  }
  if (offset + 30 + nameLen + extraLen > zipBuffer.length) {
    throw new Error("Invalid ZIP archive: truncated local file header.");
  }
  const localName = zipBuffer.subarray(offset + 30, offset + 30 + nameLen).toString("utf8");
  if (localName !== entry.name) {
    throw new Error("ZIP local header name does not match central directory.");
  }
  if (localMethod !== entry.method) {
    throw new Error("ZIP local header method does not match central directory.");
  }
  if ((localFlags & 0x08) === 0 && localCrc !== entry.crc) {
    throw new Error("ZIP local header CRC does not match central directory.");
  }
  const dataStart = offset + 30 + nameLen + extraLen;
  const dataEnd = dataStart + entry.compSize;
  if (dataEnd > zipBuffer.length) {
    throw new Error("Invalid ZIP archive: truncated entry data.");
  }
  const compressed = zipBuffer.subarray(dataStart, dataEnd);
  if (entry.method === 0) {
    return Buffer.from(compressed);
  }
  if (entry.method === 8) {
    return zlib.inflateRawSync(compressed, { maxOutputLength: Math.min(entry.uncompSize, maxBytes) });
  }
  throw new Error(`Unsupported ZIP compression method: ${entry.method}`);
}

export function extractZipSingleEntry(zipBuffer, matchPredicate, { maxBytes = 512 * 1024 * 1024 } = {}) {
  const entries = parseCentralEntries(zipBuffer);
  const matches = entries.filter((entry) => !entry.name.endsWith("/") && matchPredicate(entry.name));
  if (matches.length !== 1) {
    throw new Error(`Expected exactly 1 matching binary in ZIP archive, found ${matches.length}.`);
  }
  const entry = matches[0];
  if (entry.uncompSize > maxBytes) {
    throw new Error(`ZIP entry exceeds maximum allowed size (${maxBytes} bytes).`);
  }
  const data = readLocalEntryData(zipBuffer, entry, maxBytes);
  if (data.length !== entry.uncompSize) {
    throw new Error("ZIP entry uncompressed size mismatch.");
  }
  const actualCrc = zlib.crc32(data) >>> 0;
  if (actualCrc !== entry.crc) {
    throw new Error("ZIP entry CRC-32 verification failed.");
  }
  return { name: entry.name, data };
}
