"""
modem.py - AFSK DSP Modem & Binary Archive Container Engine
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Architectural Intent:
    Serves as the core Digital Signal Processing (DSP) and binary framing engine
    for the Cassette Tape Data Modem suite. This module is intentionally pure
    Python (using standard library `array`, `math`, `struct`, `zlib`, `hashlib`,
    and `wave`) so it runs reliably on immutable Linux distributions (such as
    Bazzite / Fedora Atomic) without requiring external C/Fortran packages.

    Two-Layer Architecture:
    1. Binary Container Layer (`TapeArchive`):
       - Encapsulates one or more arbitrary files into a single deterministic
         binary frame (`MAGIC = b"CASSETTE02"`).
       - Applies opportunistic `zlib` (level 9) compression only when it reduces
         payload size (`FLAG_COMPRESSED = 0x01`).
       - Enforces dual-layer integrity verification: an outer 32-bit CRC32 over
         the compressed payload and inner per-file 256-bit SHA-256 digests over
         the uncompressed file bytes.

    2. Physical Audio Layer (`TapeModem`):
       - Implements Kansas City Standard (KCS) Audio Frequency Shift Keying (AFSK)
         at 300 baud (`vintage`), 1200 baud (`standard`), and 2400 baud (`turbo`).
       - Uses 11-bit UART framing per byte: 1 Start bit (0/Space), 8 data bits
         (LSB-first), and 2 Stop bits (1/Mark).
       - Demodulates incoming audio via non-coherent quadrature (I/Q) matched-filter
         correlators and sub-sample start-bit edge synchronization, automatically
         ignoring spoken voice introductions and inter-track silence gaps.
"""

import sys
sys.dont_write_bytecode = True

import array
import hashlib
import io
import math
import os
import struct
import wave
import zlib
from typing import Any, Dict, List, Optional, Sequence, Tuple

from Reely_Core.audio.voice import generate_voice_cue

# =====================================================================
# ARCHIVE & CONTAINER PACKAGING (CRC32 + SHA-256 + ZLIB)
# =====================================================================

MAGIC = b"CASSETTE02"  # 10-byte container signature
FLAG_COMPRESSED = 0x01
HEADER_STRUCT = struct.Struct(">10s B Q Q I")  # 31 bytes total


class ArchiveError(Exception):
    """Raised when file packaging, checksum verification, or extraction fails."""
    pass


class TapeArchive:
    """
    Deterministic binary container that bundles files with per-file SHA-256
    hashes, opportunistic zlib compression, and an outer payload CRC32 checksum.
    """

    @staticmethod
    def pack(file_paths: List[str], compress: bool = True) -> Tuple[bytes, Dict[str, Any]]:
        """
        Packs one or more files into a single cassette archive byte buffer.

        Container Layout:
            Header (31 bytes, big-endian `>10s B Q Q I`):
              - Magic signature : 10 bytes (`b"CASSETTE02"`)
              - Flags           : 1 byte (`0x01` if zlib-compressed, `0x00` if raw)
              - Uncompressed sz : 8 bytes (uint64)
              - Payload sz      : 8 bytes (uint64)
              - Payload CRC32   : 4 bytes (uint32)
            Payload (variable length, optionally zlib-compressed):
              - File count      : 2 bytes (uint16)
              - For each file:
                  - Name length : 2 bytes (uint16)
                  - UTF-8 name  : N bytes
                  - File size   : 8 bytes (uint64)
                  - SHA-256     : 32 bytes
                  - File data   : `File size` bytes

        Args:
            file_paths: List of filesystem paths to include in the archive.
            compress: Whether to attempt level-9 zlib compression.

        Returns:
            Tuple of `(full_archive_bytes, summary_dict)`.

        Raises:
            ArchiveError: If no files are given or a file path does not exist.
        """
        if not file_paths:
            raise ArchiveError("No input files provided to pack.")

        files_data = []
        total_uncompressed = 0

        for path in file_paths:
            if not os.path.isfile(path):
                raise ArchiveError(f"File not found: {path}")

            filename = os.path.basename(path)
            with open(path, "rb") as f:
                content = f.read()

            sha256 = hashlib.sha256(content).digest()
            size = len(content)
            total_uncompressed += size
            files_data.append((filename, content, size, sha256))

        # Construct inner uncompressed stream
        raw_stream = bytearray()
        raw_stream.extend(struct.pack(">H", len(files_data)))

        for filename, content, size, sha256 in files_data:
            name_bytes = filename.encode("utf-8")
            raw_stream.extend(struct.pack(">H", len(name_bytes)))
            raw_stream.extend(name_bytes)
            raw_stream.extend(struct.pack(">Q", size))
            raw_stream.extend(sha256)
            raw_stream.extend(content)

        raw_payload = bytes(raw_stream)

        # Smart compression: only retain compressed payload if strictly smaller.
        # For large payloads (>64 KB), first probe a 64 KB slice so already-compressed
        # media (MP4/ZIP/PNG) skips expensive full-buffer level-9 zlib compression.
        flags = 0
        if compress:
            should_compress = True
            if len(raw_payload) > 65536:
                probe = zlib.compress(raw_payload[:65536], level=6)
                if len(probe) >= 65536 * 0.99:
                    should_compress = False
            if should_compress:
                compressed = zlib.compress(raw_payload, level=9)
                if len(compressed) < len(raw_payload):
                    payload = compressed
                    flags |= FLAG_COMPRESSED
                else:
                    payload = raw_payload
            else:
                payload = raw_payload
        else:
            payload = raw_payload

        crc32 = zlib.crc32(payload) & 0xFFFFFFFF
        overall_sha256 = hashlib.sha256(raw_payload).hexdigest()

        header = HEADER_STRUCT.pack(
            MAGIC,
            flags,
            total_uncompressed,
            len(payload),
            crc32
        )

        full_archive = header + payload

        summary = {
            "num_files": len(files_data),
            "files": [f[0] for f in files_data],
            "uncompressed_bytes": total_uncompressed,
            "archive_bytes": len(full_archive),
            "is_compressed": bool(flags & FLAG_COMPRESSED),
            "crc32": f"{crc32:#010x}",
            "sha256": overall_sha256
        }

        return full_archive, summary

    @staticmethod
    def unpack(archive_bytes: bytes, output_dir: str) -> List[Dict[str, Any]]:
        """
        Unpacks an archive byte buffer, verifies both the outer CRC32 checksum
        and each file's inner SHA-256 digest, and writes restored files to `output_dir`.

        Args:
            archive_bytes: Raw archive bytes demodulated from tape audio.
            output_dir: Destination folder for extracted files.

        Returns:
            List of metadata dictionaries for each restored file.

        Raises:
            ArchiveError: If headers are truncated, magic bytes mismatch, or
                CRC32 / SHA-256 verification fails.
        """
        header_size = HEADER_STRUCT.size
        if len(archive_bytes) < header_size:
            raise ArchiveError("Archive is too small or truncated.")

        magic, flags, uncompressed_size, payload_size, expected_crc = HEADER_STRUCT.unpack(
            archive_bytes[:header_size]
        )

        if magic != MAGIC:
            raise ArchiveError(
                f"Invalid magic signature: {magic!r}. Not a compatible cassette archive."
            )

        payload = archive_bytes[header_size:header_size + payload_size]
        if len(payload) != payload_size:
            raise ArchiveError(
                f"Archive truncated: expected {payload_size} bytes, got {len(payload)}."
            )

        calc_crc = zlib.crc32(payload) & 0xFFFFFFFF
        if calc_crc != expected_crc:
            raise ArchiveError(
                f"CRC32 Checksum Failed! Expected {expected_crc:#010x}, got {calc_crc:#010x}. "
                "Tape audio was noisy or corrupted."
            )

        if flags & FLAG_COMPRESSED:
            try:
                raw_stream = zlib.decompress(payload)
            except Exception as e:
                raise ArchiveError(f"Decompression error: {e}")
        else:
            raw_stream = payload

        os.makedirs(output_dir, exist_ok=True)

        offset = 0
        if len(raw_stream) < 2:
            raise ArchiveError("Corrupted archive data: missing file count.")

        num_files = struct.unpack_from(">H", raw_stream, offset)[0]
        offset += 2

        extracted = []
        for file_idx in range(num_files):
            if offset + 2 > len(raw_stream):
                raise ArchiveError(f"Truncated file entry at index {file_idx}.")
            name_len = struct.unpack_from(">H", raw_stream, offset)[0]
            offset += 2

            if offset + name_len + 40 > len(raw_stream):
                raise ArchiveError(f"Truncated file metadata at index {file_idx}.")

            name_bytes = raw_stream[offset:offset + name_len]
            offset += name_len
            filename = name_bytes.decode("utf-8", errors="replace")
            clean_filename = os.path.basename(filename) or f"file_{file_idx}.bin"

            file_size, expected_sha = struct.unpack_from(">Q 32s", raw_stream, offset)
            offset += 8 + 32

            if offset + file_size > len(raw_stream):
                raise ArchiveError(f"Truncated file content for '{clean_filename}'.")

            file_content = raw_stream[offset:offset + file_size]
            offset += file_size

            calc_sha = hashlib.sha256(file_content).digest()
            if calc_sha != expected_sha:
                raise ArchiveError(
                    f"SHA-256 hash mismatch on '{clean_filename}'! File corruption detected."
                )

            target_path = os.path.join(output_dir, clean_filename)
            with open(target_path, "wb") as f:
                f.write(file_content)

            extracted.append({
                "filename": clean_filename,
                "path": target_path,
                "size": file_size,
                "sha256": calc_sha.hex()
            })

        return extracted

    @staticmethod
    def pack_bytes(
        entries: Sequence[Tuple[str, bytes]],
        compress: bool = True,
    ) -> Tuple[bytes, Dict[str, Any]]:
        """
        Packs in-memory `(filename, content_bytes)` tuples directly into a
        `CASSETTE02` binary archive frame with per-entry SHA-256 and outer CRC32.
        """
        if not entries:
            raise ArchiveError("No in-memory entries provided to pack.")

        files_data = []
        total_uncompressed = 0
        for filename, content in entries:
            clean_name = os.path.basename(filename) or "payload.txt"
            sha256 = hashlib.sha256(content).digest()
            size = len(content)
            total_uncompressed += size
            files_data.append((clean_name, content, size, sha256))

        raw_stream = bytearray()
        raw_stream.extend(struct.pack(">H", len(files_data)))
        for clean_name, content, size, sha256 in files_data:
            name_bytes = clean_name.encode("utf-8")
            raw_stream.extend(struct.pack(">H", len(name_bytes)))
            raw_stream.extend(name_bytes)
            raw_stream.extend(struct.pack(">Q", size))
            raw_stream.extend(sha256)
            raw_stream.extend(content)

        raw_payload = bytes(raw_stream)
        flags = 0
        if compress:
            compressed = zlib.compress(raw_payload, level=9)
            if len(compressed) < len(raw_payload):
                payload = compressed
                flags |= FLAG_COMPRESSED
            else:
                payload = raw_payload
        else:
            payload = raw_payload

        crc32 = zlib.crc32(payload) & 0xFFFFFFFF
        overall_sha256 = hashlib.sha256(raw_payload).hexdigest()
        header = HEADER_STRUCT.pack(MAGIC, flags, total_uncompressed, len(payload), crc32)
        full_archive = header + payload

        summary = {
            "num_files": len(files_data),
            "files": [f[0] for f in files_data],
            "uncompressed_bytes": total_uncompressed,
            "archive_bytes": len(full_archive),
            "is_compressed": bool(flags & FLAG_COMPRESSED),
            "crc32": f"{crc32:#010x}",
            "sha256": overall_sha256,
        }
        return full_archive, summary

    @staticmethod
    def classify_payload_bytes(filename: str, content: bytes) -> Tuple[str, str]:
        """
        Classifies an in-memory archive entry into a safe Mystery Cassette Sandbox
        type label and human-readable description without executing anything.
        """
        ext = os.path.splitext(filename)[1].lower()
        head = content[:64]

        if len(head) >= 4 and head[:4] in (b"PSID", b"RSID") or ext == ".sid":
            return "Type: SID Audio", "Commodore 64 PSID/RSID 3-Voice Chiptune Audio"
        if ext in (".prg", ".p00", ".tap", ".t64", ".d64", ".crt"):
            return "Type: C64 Game Executable", f"Commodore 64 / 8-Bit Program Image ({ext})"
        if ext in (".tzx", ".z80", ".sna", ".scr", ".cdt", ".cas", ".rom", ".mx1", ".mx2", ".xex", ".atr", ".uef", ".ssd", ".bas"):
            return "Type: C64 Game Executable", f"Legacy Retro Computer Tape / Game Image ({ext})"
        if ext in (".txt", ".md", ".log", ".json", ".csv", ".ini", ".cfg", ".yaml", ".yml", ".xml", ".py", ".sh"):
            return "Type: Raw Text", f"Plain Text / Markdown Document ({ext or '.txt'})"

        # Heuristic UTF-8 printable text check for extensionless or custom files
        if content:
            sample = content[:2048]
            if b"\x00" not in sample:
                try:
                    decoded = sample.decode("utf-8")
                    printable = sum(1 for ch in decoded if ch.isprintable() or ch in "\r\n\t")
                    if printable >= len(decoded) * 0.95:
                        return "Type: Raw Text", "UTF-8 Plain Text Payload"
                except UnicodeDecodeError:
                    pass

        return "Type: Media / Binary Data", f"General Binary / Media Payload ({ext or 'binary'})"

    @classmethod
    def inspect_in_memory(cls, archive_bytes: bytes) -> Dict[str, Any]:
        """
        Safe Sandbox Header & Payload Parser:
        Validates the outer `CASSETTE02` container header, verifies the CRC32
        checksum, decompresses in memory, verifies each entry's SHA-256 digest,
        and classifies each payload (`Type: Raw Text`, `Type: SID Audio`,
        `Type: C64 Game Executable`, or `Type: Media / Binary Data`) WITHOUT
        writing any files to disk or executing any code.
        """
        header_size = HEADER_STRUCT.size
        if len(archive_bytes) < header_size:
            raise ArchiveError("Archive is too small or truncated.")

        magic, flags, uncompressed_size, payload_size, expected_crc = HEADER_STRUCT.unpack(
            archive_bytes[:header_size]
        )
        if magic != MAGIC:
            raise ArchiveError(f"Invalid magic signature: {magic!r}.")

        payload = archive_bytes[header_size:header_size + payload_size]
        if len(payload) != payload_size:
            raise ArchiveError(
                f"Archive truncated: expected {payload_size} bytes, got {len(payload)}."
            )

        calc_crc = zlib.crc32(payload) & 0xFFFFFFFF
        if calc_crc != expected_crc:
            raise ArchiveError(
                f"CRC32 Checksum Failed! Expected {expected_crc:#010x}, got {calc_crc:#010x}."
            )

        if flags & FLAG_COMPRESSED:
            try:
                raw_stream = zlib.decompress(payload)
            except Exception as e:
                raise ArchiveError(f"Decompression error: {e}")
        else:
            raw_stream = payload

        offset = 0
        if len(raw_stream) < 2:
            raise ArchiveError("Corrupted archive data: missing file count.")

        num_files = struct.unpack_from(">H", raw_stream, offset)[0]
        offset += 2

        entries: List[Dict[str, Any]] = []
        for file_idx in range(num_files):
            if offset + 2 > len(raw_stream):
                raise ArchiveError(f"Truncated file entry at index {file_idx}.")
            name_len = struct.unpack_from(">H", raw_stream, offset)[0]
            offset += 2

            if offset + name_len + 40 > len(raw_stream):
                raise ArchiveError(f"Truncated file metadata at index {file_idx}.")

            name_bytes = raw_stream[offset:offset + name_len]
            offset += name_len
            filename = name_bytes.decode("utf-8", errors="replace")
            clean_filename = os.path.basename(filename) or f"file_{file_idx}.bin"

            file_size, expected_sha = struct.unpack_from(">Q 32s", raw_stream, offset)
            offset += 8 + 32

            if offset + file_size > len(raw_stream):
                raise ArchiveError(f"Truncated file content for '{clean_filename}'.")

            file_content = raw_stream[offset:offset + file_size]
            offset += file_size

            calc_sha = hashlib.sha256(file_content).digest()
            if calc_sha != expected_sha:
                raise ArchiveError(
                    f"SHA-256 hash mismatch on '{clean_filename}'! File corruption detected."
                )

            payload_type, type_desc = cls.classify_payload_bytes(clean_filename, file_content)
            text_preview = ""
            if payload_type == "Type: Raw Text":
                text_preview = file_content.decode("utf-8", errors="replace")

            entries.append({
                "filename": clean_filename,
                "name": clean_filename,
                "size": file_size,
                "sha256": calc_sha.hex(),
                "crc_ok": True,
                "sha_ok": True,
                "payload_type": payload_type,
                "type_desc": type_desc,
                "content": file_content,
                "raw_bytes": file_content,
                "text": text_preview,
                "preview_text": text_preview[:160],
            })

        return {
            "valid": True,
            "crc_ok": True,
            "integrity_verified": True,
            "is_block_text": any(e["filename"].startswith("block_") and "__" in e["filename"] for e in entries),
            "magic": magic.decode("ascii", errors="replace"),
            "is_compressed": bool(flags & FLAG_COMPRESSED),
            "uncompressed_bytes": uncompressed_size,
            "payload_bytes": payload_size,
            "crc32": f"{calc_crc:#010x}",
            "num_files": num_files,
            "entries": entries,
            "files": entries,
        }


# =====================================================================
# AUDIO FREQUENCY SHIFT KEYING (AFSK) DSP MODEM
# =====================================================================

PROFILES: Dict[str, Dict[str, Any]] = {
    "vintage": {
        "name": "Vintage Kansas City (300 Baud)",
        "baud": 300,
        "mark_freq": 2400,
        "space_freq": 1200,
        "pilot_sec": 1.5,
        "desc": "Ultra-reliable for degraded tapes, portable players, or noisy decks."
    },
    "standard": {
        "name": "Standard Fast KCS (1200 Baud)",
        "baud": 1200,
        "mark_freq": 2400,
        "space_freq": 1200,
        "pilot_sec": 1.0,
        "desc": "Optimal balance of transfer speed (~120 B/s) and cassette reliability."
    },
    "turbo": {
        "name": "Turbo (2400 Baud)",
        "baud": 2400,
        "mark_freq": 2400,
        "space_freq": 4800,
        "pilot_sec": 1.0,
        "desc": "High-density transfer for clean decks, Type II (CrO2) tapes, or direct cables."
    }
}

# 8-byte frame synchronization sequence preceding every archive payload
SYNC_HEADER = b"\x55\xAA\x55\xAA\x7E\xD3\x91\xA5"


class ModemError(Exception):
    """Raised when audio modulation or demodulation fails."""
    pass


class TapeModem:
    """
    Kansas City Standard AFSK Modulator and Quadrature Matched-Filter Demodulator.
    """

    def __init__(self, profile_name: str = "standard", sample_rate: int = 48000):
        """
        Initializes the AFSK modem for a given baud profile and sample rate.

        Args:
            profile_name: Key in `PROFILES` ('vintage', 'standard', or 'turbo').
            sample_rate: PCM sample rate in Hz (default 48000).
        """
        if profile_name not in PROFILES:
            raise ModemError(f"Unknown profile: {profile_name}. Available: {list(PROFILES.keys())}")

        self.profile = PROFILES[profile_name]
        self.profile_name = profile_name
        self.baud: int = self.profile["baud"]
        self.mark_freq: int = self.profile["mark_freq"]
        self.space_freq: int = self.profile["space_freq"]
        self._configure_rate(sample_rate)

    def _configure_rate(self, sample_rate: int) -> None:
        """Precomputes quadrature basis tables and bit-symbol waveforms for `sample_rate`."""
        self.sample_rate = sample_rate
        self.spb = int(self.sample_rate / self.baud)

        two_pi = 2.0 * math.pi
        self.mark_cos = [math.cos(two_pi * self.mark_freq * n / self.sample_rate) for n in range(self.spb)]
        self.mark_sin = [math.sin(two_pi * self.mark_freq * n / self.sample_rate) for n in range(self.spb)]
        self.space_cos = [math.cos(two_pi * self.space_freq * n / self.sample_rate) for n in range(self.spb)]
        self.space_sin = [math.sin(two_pi * self.space_freq * n / self.sample_rate) for n in range(self.spb)]

        # Precompute exact zero-phase-drift bit waveforms when bit duration contains
        # an integer number of carrier cycles (true for 300/1200/2400 baud at 48kHz)
        self._coherent_bit_cycles = (
            (self.mark_freq * self.spb) % self.sample_rate == 0
            and (self.space_freq * self.spb) % self.sample_rate == 0
        )
        amplitude = 24000
        self._mark_bit_pcm = [
            int(amplitude * math.sin(two_pi * self.mark_freq * n / self.sample_rate))
            for n in range(self.spb)
        ]
        self._space_bit_pcm = [
            int(amplitude * math.sin(two_pi * self.space_freq * n / self.sample_rate))
            for n in range(self.spb)
        ]
        self._mark_bit_arr = array.array("h", self._mark_bit_pcm)
        self._space_bit_arr = array.array("h", self._space_bit_pcm)

        # Precompute all 256 possible 11-bit UART byte frames once per sample rate
        # as compact C-level array('h') buffers for O(1) zero-copy byte modulation
        self._byte_frames_arr: List[array.array] = []
        if self._coherent_bit_cycles:
            for byte_val in range(256):
                frame = array.array("h", self._space_bit_arr)  # Start bit (0)
                for i in range(8):
                    frame.extend(self._mark_bit_arr if ((byte_val >> i) & 1) else self._space_bit_arr)
                frame.extend(self._mark_bit_arr)  # Stop bit 1 (1)
                frame.extend(self._mark_bit_arr)  # Stop bit 2 (1)
                self._byte_frames_arr.append(frame)

    def bit_powers(self, samples: Sequence[int], start_idx: int) -> Tuple[float, float, float]:
        """
        Computes non-coherent quadrature (I^2 + Q^2) spectral energy at the Mark
        and Space frequencies over one bit window `[start_idx : start_idx + spb]`.

        Returns:
            Tuple of `(mark_power, space_power, total_signal_power)`.
        """
        spb = self.spb
        if start_idx + spb > len(samples) or start_idx < 0:
            return 0.0, 0.0, 0.0

        mark_cos = self.mark_cos
        mark_sin = self.mark_sin
        space_cos = self.space_cos
        space_sin = self.space_sin

        m_i = 0.0
        m_q = 0.0
        s_i = 0.0
        s_q = 0.0
        sig_pwr = 0.0

        for n in range(spb):
            s = samples[start_idx + n]
            sig_pwr += s * s
            m_i += s * mark_cos[n]
            m_q += s * mark_sin[n]
            s_i += s * space_cos[n]
            s_q += s * space_sin[n]

        return (m_i * m_i + m_q * m_q), (s_i * s_i + s_q * s_q), sig_pwr

    def bit_score(self, samples: Sequence[int], start_idx: int) -> float:
        """
        Computes the differential bit decision metric (`mark_power - space_power`)
        directly without redundant signal-power accumulation.
        Positive values indicate a Mark ('1' bit); negative values indicate a Space ('0' bit).
        """
        spb = self.spb
        if start_idx + spb > len(samples) or start_idx < 0:
            return 0.0

        mark_cos = self.mark_cos
        mark_sin = self.mark_sin
        space_cos = self.space_cos
        space_sin = self.space_sin

        m_i = 0.0
        m_q = 0.0
        s_i = 0.0
        s_q = 0.0

        for n in range(spb):
            s = samples[start_idx + n]
            m_i += s * mark_cos[n]
            m_q += s * mark_sin[n]
            s_i += s * space_cos[n]
            s_q += s * space_sin[n]

        return (m_i * m_i + m_q * m_q) - (s_i * s_i + s_q * s_q)

    def find_start_edge(self, samples: Sequence[int], approx_idx: int) -> int:
        """
        Refines the exact sample index of a UART falling start-bit edge (Mark -> Space)
        by maximizing the differential score transition across a +/- 1-bit search window
        using a coarse-to-fine two-pass search for single-sample accuracy at high speed.
        """
        spb = self.spb
        start_scan = max(0, approx_idx - spb)
        end_scan = min(len(samples) - spb, approx_idx + spb)
        if start_scan >= end_scan:
            return approx_idx

        bit_score = self.bit_score
        coarse_step = max(1, spb // 10)
        best_diff = -1e25
        best_coarse = approx_idx

        for k in range(start_scan, end_scan, coarse_step):
            diff = bit_score(samples, k - spb) - bit_score(samples, k)
            if diff > best_diff:
                best_diff = diff
                best_coarse = k

        if coarse_step > 1:
            fine_start = max(start_scan, best_coarse - coarse_step)
            fine_end = min(end_scan, best_coarse + coarse_step + 1)
            best_k = best_coarse
            for k in range(fine_start, fine_end):
                if k == best_coarse:
                    continue
                diff = bit_score(samples, k - spb) - bit_score(samples, k)
                if diff > best_diff:
                    best_diff = diff
                    best_k = k
            return best_k

        return best_coarse

    def encode_track_samples(
        self,
        data: bytes,
        pilot_sec: Optional[float] = None,
        voice_intro: Optional[str] = None
    ) -> Sequence[int]:
        """
        Generates raw 16-bit mono PCM samples for a single cassette track:
        [Optional Spoken Voice Cue] -> [0.2s Guard] -> [Pilot Carrier] -> [SYNC + UART Data] -> [0.4s Trailer].

        Uses contiguous C-level `array.array('h')` buffers to minimize memory
        overhead (~14x smaller than a Python int list) and maximize throughput.
        """
        if pilot_sec is None:
            pilot_sec = self.profile["pilot_sec"]

        samples = array.array("h")

        # 1. Optional spoken voice announcement
        if voice_intro:
            samples.extend(generate_voice_cue(voice_intro, target_sample_rate=self.sample_rate))

        # 2. Short lead-in silence guard (0.2s)
        samples.extend(array.array("h", [0]) * int(self.sample_rate * 0.2))

        full_stream = SYNC_HEADER + data

        if self._coherent_bit_cycles and self._byte_frames_arr:
            # Fast, zero-phase-drift synthesis using precomputed cycle-aligned C arrays
            mark_bit_arr = self._mark_bit_arr
            byte_frames = self._byte_frames_arr

            pilot_bits = max(1, int(round(pilot_sec * self.baud)))
            samples.extend(mark_bit_arr * pilot_bits)

            for b in full_stream:
                samples.extend(byte_frames[b])

            trailer_bits = max(1, int(round(0.4 * self.baud)))
            samples.extend(mark_bit_arr * trailer_bits)
        else:
            # Fallback continuous-phase accumulator for arbitrary non-multiple sample rates
            phase = 0.0
            two_pi = 2.0 * math.pi
            d_mark = two_pi * self.mark_freq / self.sample_rate
            d_space = two_pi * self.space_freq / self.sample_rate
            amplitude = 24000
            sin_fn = math.sin

            pilot_samples = int(self.sample_rate * pilot_sec)
            for _ in range(pilot_samples):
                samples.append(int(amplitude * sin_fn(phase)))
                phase += d_mark
                if phase >= two_pi:
                    phase -= two_pi

            for b in full_stream:
                bits = (0, (b) & 1, (b >> 1) & 1, (b >> 2) & 1, (b >> 3) & 1,
                        (b >> 4) & 1, (b >> 5) & 1, (b >> 6) & 1, (b >> 7) & 1, 1, 1)
                for bit in bits:
                    delta = d_mark if bit == 1 else d_space
                    for _ in range(self.spb):
                        samples.append(int(amplitude * sin_fn(phase)))
                        phase += delta
                        if phase >= two_pi:
                            phase -= two_pi

            for _ in range(int(self.sample_rate * 0.4)):
                samples.append(int(amplitude * sin_fn(phase)))
                phase += d_mark
                if phase >= two_pi:
                    phase -= two_pi

        # 5. Trailing silence cushion (0.2s)
        samples.extend(array.array("h", [0]) * int(self.sample_rate * 0.2))
        return samples

    @staticmethod
    def _samples_to_wav_bytes(samples: Sequence[int], sample_rate: int) -> bytes:
        """Serializes 16-bit signed PCM samples into a standard RIFF WAV byte buffer."""
        if isinstance(samples, array.array) and samples.typecode == "h":
            pcm_arr = array.array("h", samples) if sys.byteorder != "little" else samples
        else:
            pcm_arr = array.array("h", samples)
        if sys.byteorder != "little":
            pcm_arr.byteswap()
        bio = io.BytesIO()
        with wave.open(bio, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm_arr.tobytes())
        return bio.getvalue()

    def encode_to_wav(
        self,
        data: bytes,
        pilot_sec: Optional[float] = None,
        voice_intro: Optional[str] = None
    ) -> bytes:
        """
        Encodes a single archive track into a complete 16-bit mono PCM WAV byte buffer.
        """
        samples = self.encode_track_samples(data, pilot_sec=pilot_sec, voice_intro=voice_intro)
        return self._samples_to_wav_bytes(samples, self.sample_rate)

    def encode_bulk_album(self, tracks_info: List[Dict[str, Any]]) -> bytes:
        """
        Encodes multiple sequential tracks into a single continuous cassette WAV file,
        inserting spoken voice announcements before each track and a 2.5-second
        silence gap between tracks.
        """
        all_samples = array.array("h")
        silence_gap = array.array("h", [0]) * int(self.sample_rate * 2.5)

        for idx, item in enumerate(tracks_info):
            data = item["data"]
            voice_text = item.get("voice_text")
            track_samples = self.encode_track_samples(data, voice_intro=voice_text)
            all_samples.extend(track_samples)
            if idx < len(tracks_info) - 1:
                all_samples.extend(silence_gap)

        return self._samples_to_wav_bytes(all_samples, self.sample_rate)

    def decode_from_wav_bytes(self, wav_bytes: bytes) -> List[bytes]:
        """
        Parses a WAV byte buffer, downmixes stereo to mono if necessary, adapts
        to the recording's sample rate, and demodulates all cassette tracks found.

        Returns:
            List of recovered `TapeArchive` byte buffers (one per track).

        Raises:
            ModemError: If the WAV header is invalid or no valid tracks are found.
        """
        bio = io.BytesIO(wav_bytes)
        try:
            with wave.open(bio, "rb") as wf:
                channels = wf.getnchannels()
                sampwidth = wf.getsampwidth()
                framerate = wf.getframerate()
                nframes = wf.getnframes()
                raw_data = wf.readframes(nframes)
        except Exception as e:
            raise ModemError(f"Failed to read WAV audio: {e}")

        if sampwidth != 2:
            raise ModemError("Audio must be 16-bit PCM.")

        pcm_arr = array.array("h")
        pcm_arr.frombytes(raw_data)
        if sys.byteorder != "little":
            pcm_arr.byteswap()

        if channels == 1:
            samples: Sequence[int] = pcm_arr
        else:
            # Downmix multi-channel audio to mono by averaging first two channels
            total_samples = len(pcm_arr)
            samples = array.array(
                "h",
                (
                    (pcm_arr[i] + pcm_arr[i + 1]) >> 1
                    for i in range(0, total_samples - (total_samples % channels), channels)
                ),
            )

        if framerate != self.sample_rate:
            self._configure_rate(framerate)

        return self.scan_and_demodulate_all(samples)

    def scan_and_demodulate_all(self, samples: Sequence[int]) -> List[bytes]:
        """
        Scans through an entire PCM sample buffer, locking onto each track's pilot
        carrier tone, synchronizing on `SYNC_HEADER`, and extracting every recorded
        archive container.

        Args:
            samples: Sequence of 16-bit signed mono PCM samples.

        Returns:
            List of raw archive byte buffers recovered from the audio stream.

        Raises:
            ModemError: If no valid carrier pilot tones or tracks are detected.
        """
        N = len(samples)
        spb = self.spb
        curr_idx = 0
        decoded_tracks: List[bytes] = []
        max_possible_bytes = (N // (spb * 10)) + 65536
        bit_score = self.bit_score
        bit_powers = self.bit_powers
        find_start_edge = self.find_start_edge

        while curr_idx < N - spb * 30:
            idx = curr_idx
            pilot_locked = -1
            consecutive = 0

            # Dynamic squelch check using C-speed slice min/max to ignore dead air
            window_len = min(N - idx, self.sample_rate * 2)
            if window_len <= spb * 30:
                break
            win_slice = samples[idx:idx + window_len]
            local_peak = max(max(win_slice), -min(win_slice))
            squelch = min(2000.0, max(150.0, local_peak * 0.15))

            while idx < N - spb * 30:
                bit_slice = samples[idx:idx + spb]
                s_max = max(max(bit_slice), -min(bit_slice))
                if s_max > squelch:
                    m_pwr, s_pwr, _ = bit_powers(samples, idx)
                    purity = m_pwr / (m_pwr + s_pwr + 1e-9)
                    if purity > 0.82:
                        consecutive += 1
                        if consecutive >= 15:
                            pilot_locked = idx
                            break
                    else:
                        consecutive = 0
                else:
                    consecutive = 0
                idx += spb

            if pilot_locked == -1:
                break  # No further pilot tones found in the recording

            # Demodulate UART byte stream starting from the locked pilot tone
            recovered = bytearray()
            idx = pilot_locked
            sync_found = False
            payload_start_idx = -1
            expected_track_len = -1
            track_extracted = False
            scan_step = max(2, spb // 20)
            stop_advance = int(10.25 * spb)
            sync_len = len(SYNC_HEADER)
            hdr_len = HEADER_STRUCT.size

            while idx < N - spb * 12:
                if bit_score(samples, idx) < 0:
                    edge = find_start_edge(samples, idx)
                    if bit_score(samples, edge) < 0:
                        byte_val = 0
                        for b in range(8):
                            pos = edge + (b + 1) * spb
                            if bit_score(samples, pos) > 0:
                                byte_val |= (1 << b)

                        stop_pos = edge + 9 * spb
                        if bit_score(samples, stop_pos) > 0:
                            recovered.append(byte_val)

                            if not sync_found and len(recovered) >= sync_len:
                                if recovered[-sync_len:] == SYNC_HEADER:
                                    sync_found = True
                                    payload_start_idx = len(recovered)

                            # Parse container header once when 31 bytes have arrived, then O(1) length check
                            if sync_found:
                                rx_payload_len = len(recovered) - payload_start_idx
                                if expected_track_len == -1 and rx_payload_len >= hdr_len:
                                    header_slice = bytes(
                                        recovered[payload_start_idx:payload_start_idx + hdr_len]
                                    )
                                    if header_slice.startswith(MAGIC):
                                        _, _, _, payload_size, _ = HEADER_STRUCT.unpack(header_slice)
                                        if 0 < payload_size <= max_possible_bytes:
                                            expected_track_len = hdr_len + payload_size

                                if expected_track_len != -1 and rx_payload_len >= expected_track_len:
                                    decoded_tracks.append(
                                        bytes(
                                            recovered[
                                                payload_start_idx:payload_start_idx + expected_track_len
                                            ]
                                        )
                                    )
                                    track_extracted = True
                                    # Advance cursor past the trailer tone into the inter-track gap
                                    curr_idx = edge + 10 * spb + int(self.sample_rate * 1.0)
                                    break

                            idx = edge + stop_advance
                            continue
                idx += scan_step

            if not track_extracted:
                curr_idx = pilot_locked + self.sample_rate * 2

        if not decoded_tracks:
            raise ModemError("No valid cassette carrier pilot tones or tracks detected in audio.")

        return decoded_tracks


# =====================================================================
# TWO-WAY BLOCK-PARSING TEXT & DATA STORAGE CODEC
# =====================================================================

class BlockTextCodec:
    """
    Two-way FSK block-parsing text & data encoder/decoder designed for analogue
    cassette tape storage.

    Splits raw text (or `.txt` / `.md` files) into discrete, CRC32 + SHA-256
    protected FSK data blocks so long documents survive analog tape dropouts
    and can be demodulated block-by-block back into plain text in the console.
    """

    @staticmethod
    def _split_utf8_blocks(text: str, block_size: int = 256) -> List[bytes]:
        """Splits a UTF-8 string into byte chunks of at most `block_size` without splitting multi-byte codepoints."""
        raw = text.encode("utf-8")
        if not raw:
            return [b""]
        block_size = max(64, int(block_size))
        if len(raw) <= block_size:
            return [raw]

        blocks: List[bytes] = []
        idx = 0
        n = len(raw)
        while idx < n:
            end = min(n, idx + block_size)
            # Do not split in the middle of a UTF-8 continuation byte (0b10xxxxxx)
            while end < n and end > idx and (raw[end] & 0xC0) == 0x80:
                end -= 1
            if end == idx:
                end = min(n, idx + block_size)
            blocks.append(raw[idx:end])
            idx = end
        return blocks

    @classmethod
    def encode_text_to_wav(
        cls,
        text: str,
        doc_name: str = "cassette_note.txt",
        profile_name: str = "standard",
        block_size: int = 256,
        voice_on: bool = False,
    ) -> Tuple[bytes, Dict[str, Any]]:
        """
        Segments `text` into sequential FSK blocks of `block_size` bytes, wraps
        each block in a CRC32/SHA-256 verified `CASSETTE02` frame, and modulates
        the block sequence into 48 kHz mono PCM `.wav` bytes.
        """
        clean_doc = os.path.basename(doc_name.strip()) or "cassette_note.txt"
        if not os.path.splitext(clean_doc)[1]:
            clean_doc += ".txt"

        chunks = cls._split_utf8_blocks(text, block_size=block_size)
        num_blocks = len(chunks)
        modem = TapeModem(profile_name=profile_name)

        tracks_data: List[Dict[str, Any]] = []
        block_reports: List[Dict[str, Any]] = []

        for idx, chunk_bytes in enumerate(chunks, 1):
            if num_blocks == 1:
                blk_fname = clean_doc
            else:
                blk_fname = f"block_{idx:03d}_of_{num_blocks:03d}__{clean_doc}"

            arc_bytes, summary = TapeArchive.pack_bytes([(blk_fname, chunk_bytes)], compress=True)
            voice_cue = None
            if voice_on and idx == 1:
                total_kb = max(1, round(len(text.encode("utf-8")) / 1024))
                voice_cue = (
                    f"Text data storage. Document: {clean_doc}. "
                    f"{num_blocks} block{'s' if num_blocks != 1 else ''}, {total_kb} kilobytes. "
                    "Data begins in three, two, one."
                )

            tracks_data.append({
                "filename": blk_fname,
                "data": arc_bytes,
                "voice_text": voice_cue,
                "summary": summary,
            })
            block_reports.append({
                "block_index": idx,
                "total_blocks": num_blocks,
                "filename": blk_fname,
                "raw_bytes": len(chunk_bytes),
                "archive_bytes": len(arc_bytes),
                "crc32": summary["crc32"],
                "sha256": hashlib.sha256(chunk_bytes).hexdigest(),
            })

        wav_bytes = modem.encode_bulk_album(tracks_data)
        duration_sec = max(0.0, (len(wav_bytes) - 44) / (48000 * 2))

        raw_utf8 = text.encode("utf-8")
        meta = {
            "doc_name": clean_doc,
            "profile": profile_name,
            "baud": PROFILES[profile_name]["baud"],
            "block_size": block_size,
            "num_blocks": num_blocks,
            "block_count": num_blocks,
            "total_chars": len(text),
            "total_bytes": len(raw_utf8),
            "sha256": hashlib.sha256(raw_utf8).hexdigest(),
            "wav_bytes": len(wav_bytes),
            "duration_sec": duration_sec,
            "blocks": block_reports,
        }
        return wav_bytes, meta

    @classmethod
    def decode_wav_to_text(
        cls,
        wav_bytes: bytes,
        profile_name: str = "standard",
    ) -> Tuple[str, Dict[str, Any]]:
        """
        Demodulates an FSK cassette `.wav` recording block-by-block, verifies
        outer CRC32 and inner SHA-256 checksums in memory, and reconstructs the
        original plain text safely without writing or executing any binaries.
        """
        modem = TapeModem(profile_name=profile_name)
        decoded_tracks = modem.decode_from_wav_bytes(wav_bytes)

        text_parts: List[str] = []
        block_reports: List[Dict[str, Any]] = []
        non_text_entries: List[Dict[str, Any]] = []
        primary_doc_name = "decoded_text.txt"
        total_bytes = 0

        for tr_idx, arc_bytes in enumerate(decoded_tracks, 1):
            inspected = TapeArchive.inspect_in_memory(arc_bytes)
            for entry in inspected["entries"]:
                fname = entry["filename"]
                # Strip block_XXX_of_YYY__ prefix to recover original document filename
                if fname.startswith("block_") and "__" in fname:
                    orig_doc = fname.split("__", 1)[1]
                    if primary_doc_name == "decoded_text.txt" and orig_doc:
                        primary_doc_name = orig_doc
                elif primary_doc_name == "decoded_text.txt":
                    primary_doc_name = fname

                total_bytes += entry["size"]
                block_reports.append({
                    "block_index": tr_idx,
                    "filename": fname,
                    "size": entry["size"],
                    "payload_type": entry["payload_type"],
                    "crc32": inspected["crc32"],
                    "sha256": entry["sha256"],
                })

                if entry["payload_type"] == "Type: Raw Text":
                    text_parts.append(entry["text"])
                else:
                    non_text_entries.append({
                        "filename": fname,
                        "size": entry["size"],
                        "payload_type": entry["payload_type"],
                        "type_desc": entry["type_desc"],
                        "sha256": entry["sha256"],
                    })

        full_text = "".join(text_parts)
        meta = {
            "doc_name": primary_doc_name,
            "num_blocks": len(block_reports),
            "blocks_recovered": len(block_reports),
            "total_bytes": total_bytes,
            "text": full_text,
            "verified": True,
            "blocks": block_reports,
            "non_text_entries": non_text_entries,
        }
        return full_text, meta

