/* Logical clock for tt++ under the e2e harness (task 10-12-e2e-clock, design §2-§3).
 *
 * Loaded with DYLD_INSERT_LIBRARIES; TTE_CLOCK_FILE names the clock map that the
 * harness created (e2e/ttekit/lclock.py). tt++ 2.02.61 imports these calls (nm -u):
 * gettimeofday, time, select, connect, read, write, close.
 *
 * - gettimeofday / time return logical_us (one source: %T and %U never disagree).
 * - select(0, NULL, NULL, NULL, timeout) with a non-zero timeout is the main-loop
 *   pulse sleep (update.c mainloop end). It waits (real time) while the fake MUD is
 *   behind, advances logical_us by one pulse (capped at limit_us), waits again so
 *   the MUD's work at the new instant has landed before the pulse runs, and returns
 *   0 without sleeping. At limit_us the clock stops and the call sleeps for real
 *   (no busy loop; the harness real-time guard ends the run).
 * - select whose only set is a read set holding just stdin, with a non-zero timeout, is
 *   the connect retry wait (session.c connect_session, CONNECT RETRY): a logical sleep.
 *   It returns early when stdin is readable, otherwise advances the clock pulse by pulse
 *   (waiting for the MUD at each, as the pulse sleep does) and returns 0.
 * - Every other select and usleep pass through.
 * - connect to the MUD port (header mud_port) takes a slot keyed by the local port
 *   (getsockname); read / write / close on that fd count tt_in / tt_out / tt_open.
 *   A non-blocking connect (EINPROGRESS, tt++ with CONNECT RETRY) takes its slot only
 *   once it is connected (getpeername), at the next read / write / pulse on it: refused
 *   attempts, closed inside connect_mud, never take a slot.
 * - popen / system (#SCRIPT / #SYSTEM) cost no logical time, unless the map's perturbation
 *   (pert_seed != 0, pert_dims bit LC_PERT_SCRIPT; task 10-21-lclock-perturb) draws a cost of
 *   0..script_max pulses per call. The cost is debt: the next pulse sleep advances the clock by
 *   max(pulse, debt) in steps of one pulse, waiting for the MUD at each (never mid-pulse), so
 *   the MUD's work in that span lands in tt++'s socket before its next pulse, as in real time
 *   while tt++ is blocked in a child.
 * - A missing or malformed clock file ends the process with a message (exit 70).
 * - Cost probe (task 10-23-fh-runtime-cost, design §1.2): only when TTE_PROBE_LOG names a file,
 *   every child (pclose of a popen, return of a system), every fopen(*.tin, "r…") and the exit
 *   append one JSONL row there; a system(": tte-probe-mark …") becomes a mark row and spawns
 *   nothing. Unset: no file is opened and every call passes through as before (the child ordinal
 *   nchildren, the key of the perturbation draws, counts the same calls either way). The same
 *   rows come from e2e/probe/costprobe.c on the real clock.
 *
 * Map layout (keep in sync with e2e/ttekit/lclock.py; e2e/selftest/test_lclock.py
 * compares the LC_* defines below with the Python constants). Little-endian int64
 * fields, each with exactly one writer:
 *
 *   header (128 bytes)                        writer
 *     0  magic       "TTECLOCK"               harness (create)
 *     8  version     3                        harness (create)
 *    16  logical_us  the clock                harness (create), tt++ (advance)
 *    24  limit_us    absolute cap             harness
 *    32  mud_due_us  earliest MUD work        harness (INT64_MAX = none)
 *    40  mud_port    fake MUD listen port     harness
 *    48  nslots      32                       harness (create)
 *    56  tt_pulses   pulses advanced          tt++ (diagnostic)
 *    64  tt_parked   0 running, 1 parked at a pulse boundary, 2 exited   tt++
 *    72  pert_seed   perturbation seed, 0 = off   harness (create)
 *    80  pert_dims   bit 0: script cost           harness (create)
 *    88  script_max  pulses one child may cost    harness (create)
 *    96  reserved    0 (to 128)
 *   slot i at 128 + 64*i (32 slots)
 *     0  port        client local port        tt++ (0 = free)
 *     8  tt_out      bytes tt++ wrote         tt++
 *    16  tt_in       bytes tt++ read          tt++
 *    24  tt_open     1 open, 0 closed         tt++
 *    32  mud_in      bytes the MUD read       harness
 *    40  mud_out     bytes the MUD wrote      harness
 *    48  mud_open    0 not accepted, 1 open, 2 closed by the MUD   harness
 *    56  mud_eof     1 = the MUD read EOF (tt++ closed or reset)   harness
 *
 * Read order of the wait check: mud_due_us, then the slot counters, then
 * mud_due_us again. The harness publishes a blocking due before it acks input
 * (mud_in) and updates mud_out before it releases a due, so either order of its
 * two writes is caught by one of the two due reads.
 *
 * tt_parked: 1 while tt++ waits inside the pulse sleep (and inside each wait of the
 * connect-retry logical sleep), where it does no I/O and cannot leave while a due
 * <= logical_us is published; 0 while it runs a pulse; 2 once it has exited (exit(),
 * after cleanup_session closed its sockets). The fake MUD reacts to tt++'s input,
 * connects and EOFs only while it is non-zero, holding a due first: a reaction never
 * lands in the middle of a pulse, where whether tt++ sees it in the same pulse (more
 * writes after the MUD closed: EPIPE) would depend on real microseconds.
 */
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <mach-o/dyld.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <netinet/tcp_fsm.h>
#include <sqlite3.h>
#include <stdarg.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

#define LC_MAGIC 0x4B434F4C43455454
#define LC_VERSION 3
#define LC_NSLOTS 32
#define LC_HDR_SIZE 128
#define LC_SLOT_SIZE 64
#define LC_SIZE 2176

#define LC_OFF_MAGIC 0
#define LC_OFF_VERSION 8
#define LC_OFF_LOGICAL_US 16
#define LC_OFF_LIMIT_US 24
#define LC_OFF_MUD_DUE_US 32
#define LC_OFF_MUD_PORT 40
#define LC_OFF_NSLOTS 48
#define LC_OFF_TT_PULSES 56
#define LC_OFF_TT_PARKED 64
#define LC_OFF_PERT_SEED 72
#define LC_OFF_PERT_DIMS 80
#define LC_OFF_SCRIPT_MAX 88

#define LC_PERT_SCRIPT 1

#define LC_SLOT_PORT 0
#define LC_SLOT_TT_OUT 8
#define LC_SLOT_TT_IN 16
#define LC_SLOT_TT_OPEN 24
#define LC_SLOT_MUD_IN 32
#define LC_SLOT_MUD_OUT 40
#define LC_SLOT_MUD_OPEN 48
#define LC_SLOT_MUD_EOF 56

#define LC_MUD_NEW 0
#define LC_MUD_OPEN 1
#define LC_MUD_CLOSED 2

#define LC_TT_RUNNING 0
#define LC_TT_PARKED 1
#define LC_TT_EXITED 2

/* tt++ pulse lengths (update.c: 1000000 / PULSE_PER_SECOND, x10 when hibernating). */
#define LC_PULSE_US 10000
#define LC_HIBERNATE_PULSE_US 100000
#define LC_POLL_NS 50000

typedef struct {
    int64_t port, tt_out, tt_in, tt_open, mud_in, mud_out, mud_open, mud_eof;
} lc_slot;

typedef struct {
    int64_t magic, version, logical_us, limit_us, mud_due_us, mud_port, nslots, tt_pulses, tt_parked;
    int64_t pert_seed, pert_dims, script_max;
    int64_t reserved[4];
    lc_slot slot[LC_NSLOTS];
} lc_map;

_Static_assert(__BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__, "map is little-endian");
_Static_assert(sizeof(lc_slot) == LC_SLOT_SIZE, "slot size");
_Static_assert(sizeof(lc_map) == LC_SIZE, "map size");
_Static_assert(offsetof(lc_map, slot) == LC_HDR_SIZE, "header size");
_Static_assert(offsetof(lc_map, magic) == LC_OFF_MAGIC, "magic");
_Static_assert(offsetof(lc_map, version) == LC_OFF_VERSION, "version");
_Static_assert(offsetof(lc_map, logical_us) == LC_OFF_LOGICAL_US, "logical_us");
_Static_assert(offsetof(lc_map, limit_us) == LC_OFF_LIMIT_US, "limit_us");
_Static_assert(offsetof(lc_map, mud_due_us) == LC_OFF_MUD_DUE_US, "mud_due_us");
_Static_assert(offsetof(lc_map, mud_port) == LC_OFF_MUD_PORT, "mud_port");
_Static_assert(offsetof(lc_map, nslots) == LC_OFF_NSLOTS, "nslots");
_Static_assert(offsetof(lc_map, tt_pulses) == LC_OFF_TT_PULSES, "tt_pulses");
_Static_assert(offsetof(lc_map, tt_parked) == LC_OFF_TT_PARKED, "tt_parked");
_Static_assert(offsetof(lc_map, pert_seed) == LC_OFF_PERT_SEED, "pert_seed");
_Static_assert(offsetof(lc_map, pert_dims) == LC_OFF_PERT_DIMS, "pert_dims");
_Static_assert(offsetof(lc_map, script_max) == LC_OFF_SCRIPT_MAX, "script_max");
_Static_assert(offsetof(lc_slot, port) == LC_SLOT_PORT, "port");
_Static_assert(offsetof(lc_slot, tt_out) == LC_SLOT_TT_OUT, "tt_out");
_Static_assert(offsetof(lc_slot, tt_in) == LC_SLOT_TT_IN, "tt_in");
_Static_assert(offsetof(lc_slot, tt_open) == LC_SLOT_TT_OPEN, "tt_open");
_Static_assert(offsetof(lc_slot, mud_in) == LC_SLOT_MUD_IN, "mud_in");
_Static_assert(offsetof(lc_slot, mud_out) == LC_SLOT_MUD_OUT, "mud_out");
_Static_assert(offsetof(lc_slot, mud_open) == LC_SLOT_MUD_OPEN, "mud_open");
_Static_assert(offsetof(lc_slot, mud_eof) == LC_SLOT_MUD_EOF, "mud_eof");

#define DYLD_INTERPOSE(_replacement, _replacee)                                  \
    __attribute__((used)) static struct {                                      \
        const void *replacement;                                               \
        const void *replacee;                                                  \
    } _interpose_##_replacee __attribute__((section("__DATA,__interpose"))) = { \
        (const void *)(unsigned long)&_replacement,                            \
        (const void *)(unsigned long)&_replacee};

#define LOAD(p) __atomic_load_n(&(p), __ATOMIC_ACQUIRE)
#define STORE(p, v) __atomic_store_n(&(p), (v), __ATOMIC_RELEASE)

static lc_map *map;
/* Zero-initialised = nothing tracked: libSystem calls read / write / close before the
 * constructor has run (map is NULL until then; every hook passes through). */
static uint8_t fd_slot[FD_SETSIZE]; /* fd -> slot index + 1, 0 = not a MUD connection */
static int slot_fd[LC_NSLOTS];      /* slot index -> fd + 1, 0 = closed or free */
static uint8_t fd_pending[FD_SETSIZE]; /* non-blocking MUD connect not yet known to succeed */
static int npending;
static pid_t tt_pid; /* the process that mapped the clock (a forked child is not tt++) */
static int64_t debt_us;   /* perturbation: child-process cost not yet paid (paid at the pulse sleep) */
static uint64_t nchildren; /* popen / system calls so far: the key of each cost draw */

/* ---- Tier 3 fast-path feature flags (default 1; set env to "0" to disable) ---- */
static int fast_cov_on = 1;
static int fast_sqlite_on = 1;
static int fast_builtins_on = 1;

static int env_flag_enabled(const char *name) {
    const char *v = getenv(name);
    if (!v || !*v)
        return 1;
    if (strcmp(v, "0") == 0 || strcmp(v, "false") == 0 || strcmp(v, "off") == 0)
        return 0;
    return 1;
}

/* ---- Tier 3 shared in-memory popen stream table & dynamic buffer ---- */
#define FAST_STREAM_MAX 16

typedef struct {
    char *data;
    size_t len;
    size_t cap;
    int oom;
} fast_buf;

static void fb_init(fast_buf *b) {
    b->data = NULL;
    b->len = 0;
    b->cap = 0;
    b->oom = 0;
}

static void fb_free(fast_buf *b) {
    free(b->data);
    b->data = NULL;
    b->len = 0;
    b->cap = 0;
}

static int fb_reserve(fast_buf *b, size_t extra) {
    if (b->oom)
        return 0;
    if (b->len + extra + 1 <= b->cap)
        return 1;
    size_t ncap = b->cap ? b->cap * 2 : 256;
    while (ncap < b->len + extra + 1)
        ncap *= 2;
    char *p = realloc(b->data, ncap);
    if (!p) {
        b->oom = 1;
        return 0;
    }
    b->data = p;
    b->cap = ncap;
    return 1;
}

static void fb_append(fast_buf *b, const char *s, size_t n) {
    if (n == 0 || !fb_reserve(b, n))
        return;
    memcpy(b->data + b->len, s, n);
    b->len += n;
    b->data[b->len] = '\0';
}

static void fb_append_c(fast_buf *b, char c) {
    if (!fb_reserve(b, 1))
        return;
    b->data[b->len++] = c;
    b->data[b->len] = '\0';
}

static void fb_append_str(fast_buf *b, const char *s) {
    fb_append(b, s, strlen(s));
}

typedef struct {
    FILE *f;
    char *buf;
    size_t len;
    size_t pos;
    int wait_status;
} fast_stream;

static fast_stream fast_streams[FAST_STREAM_MAX];

static int fast_stream_readfn(void *cookie, char *out, int n) {
    fast_stream *s = (fast_stream *)cookie;
    if (!s || n <= 0 || s->pos >= s->len)
        return 0;
    size_t avail = s->len - s->pos;
    size_t take = (size_t)n < avail ? (size_t)n : avail;
    memcpy(out, s->buf + s->pos, take);
    s->pos += take;
    return (int)take;
}

static int fast_stream_closefn(void *cookie) {
    fast_stream *s = (fast_stream *)cookie;
    if (s) {
        free(s->buf);
        s->buf = NULL;
        s->len = 0;
        s->pos = 0;
        s->f = NULL;
    }
    return 0;
}

static FILE *fast_stream_open(char *buf, size_t len, int exit_code) {
    for (int i = 0; i < FAST_STREAM_MAX; i++) {
        if (fast_streams[i].f == NULL) {
            fast_streams[i].buf = buf;
            fast_streams[i].len = len;
            fast_streams[i].pos = 0;
            fast_streams[i].wait_status = (exit_code & 0xff) << 8;
            FILE *f = funopen(&fast_streams[i], fast_stream_readfn, NULL, NULL, fast_stream_closefn);
            if (!f) {
                free(buf);
                fast_streams[i].buf = NULL;
                return NULL;
            }
            fast_streams[i].f = f;
            return f;
        }
    }
    free(buf);
    return NULL;
}

/* ---- T3.2 in-process libsqlite3 interposer (4-slot handle cache, flushed before real child / exit) ---- */
#define SQL_CACHE_SLOTS 4

typedef struct {
    sqlite3 *db;
    dev_t dev;
    ino_t ino;
    char path[512];
    char cwd[512];
    uint64_t lru;
} sql_slot;

static sql_slot sql_cache[SQL_CACHE_SLOTS];
static uint64_t sql_lru_clock = 0;

static void sql_slot_close(sql_slot *s) {
    if (s->db) {
        sqlite3_close(s->db);
        s->db = NULL;
    }
    s->path[0] = '\0';
    s->cwd[0] = '\0';
    s->dev = 0;
    s->ino = 0;
    s->lru = 0;
}

static void fast_sqlite_flush_all(void) {
    for (int i = 0; i < SQL_CACHE_SLOTS; i++)
        sql_slot_close(&sql_cache[i]);
}

static int sql_safe_path_char(unsigned char c) {
    return (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') ||
           c == '_' || c == '.' || c == '/' || c == '-';
}

static int sql_is_ascii_space(unsigned char c) {
    return c == ' ' || c == '\t' || c == '\n' || c == '\r' || c == '\f' || c == '\v';
}

static int sql_starts_kw_ci(const char *s, const char *kw) {
    while (*s && sql_is_ascii_space((unsigned char)*s))
        s++;
    size_t klen = strlen(kw);
    for (size_t i = 0; i < klen; i++) {
        unsigned char a = (unsigned char)s[i];
        unsigned char b = (unsigned char)kw[i];
        if (a >= 'a' && a <= 'z')
            a = (unsigned char)(a - 'a' + 'A');
        if (a != b)
            return 0;
    }
    unsigned char next = (unsigned char)s[klen];
    return next == '\0' || sql_is_ascii_space(next) || next == ';' || next == '(';
}

/* Parse pkg/pkg_db.tin public command form:
 *   sqlite3 -bail -cmd '.timeout <t>' [-separator '<sep>'] <db> <single-quoted-sql> 2>&1; echo __ttv3_rc__=$?
 * Returns 1 on exact match, 0 to fall back to real popen. */
static int parse_sqlite_cmd(const char *cmd, int *timeout_ms, char *sep, size_t sep_sz,
                            char *db_path, size_t db_sz, fast_buf *sql_out) {
    static const char prefix[] = "sqlite3 -bail -cmd '.timeout ";
    static const char suffix[] = " 2>&1; echo __ttv3_rc__=$?";
    const char *p = cmd;
    if (!p || strncmp(p, prefix, sizeof(prefix) - 1) != 0)
        return 0;
    p += sizeof(prefix) - 1;

    if (*p < '0' || *p > '9')
        return 0;
    long t_val = 0;
    while (*p >= '0' && *p <= '9') {
        t_val = t_val * 10 + (*p - '0');
        if (t_val > 600000)
            return 0;
        p++;
    }
    if (p[0] != '\'' || p[1] != ' ')
        return 0;
    p += 2;
    *timeout_ms = (int)t_val;

    snprintf(sep, sep_sz, "|");
    static const char sep_flag[] = "-separator '";
    if (strncmp(p, sep_flag, sizeof(sep_flag) - 1) == 0) {
        p += sizeof(sep_flag) - 1;
        size_t slen = 0;
        while (*p && *p != '\'') {
            unsigned char c = (unsigned char)*p;
            if (c < 0x20 || slen + 1 >= sep_sz)
                return 0;
            sep[slen++] = *p++;
        }
        if (slen == 0 || p[0] != '\'' || p[1] != ' ')
            return 0;
        sep[slen] = '\0';
        p += 2;
    }

    /* <db> path: unquoted safe path or single-quoted safe path */
    size_t dlen = 0;
    int quoted_db = 0;
    if (*p == '\'') {
        quoted_db = 1;
        p++;
    }
    while (*p && (quoted_db ? (*p != '\'') : (*p != ' '))) {
        unsigned char c = (unsigned char)*p;
        if (!sql_safe_path_char(c) || dlen + 1 >= db_sz)
            return 0;
        db_path[dlen++] = *p++;
    }
    if (dlen == 0 || db_path[0] == '-' || db_path[0] == ':')
        return 0;
    db_path[dlen] = '\0';
    if (quoted_db) {
        if (*p != '\'')
            return 0;
        p++;
    }
    if (*p != ' ')
        return 0;
    p++;

    /* <q>: single-quoted SQL using _DbShellQuote's '"'"' escape */
    if (*p != '\'')
        return 0;
    p++;
    int closed = 0;
    while (*p) {
        if (*p == '\'') {
            if (p[1] == '"' && p[2] == '\'' && p[3] == '"' && p[4] == '\'') {
                fb_append_c(sql_out, '\'');
                p += 5;
                continue;
            }
            p++;
            closed = 1;
            break;
        }
        fb_append_c(sql_out, *p++);
    }
    if (!closed || sql_out->oom)
        return 0;
    if (strcmp(p, suffix) != 0)
        return 0;

    /* Reject sqlite3 CLI dot-commands (leading '.') so real sqlite3 handles them. */
    const char *q = sql_out->data ? sql_out->data : "";
    while (*q && sql_is_ascii_space((unsigned char)*q))
        q++;
    if (*q == '.')
        return 0;
    return 1;
}

static sql_slot *sql_cache_acquire(const char *db_path, int timeout_ms) {
    char cwd[512];
    if (!getcwd(cwd, sizeof(cwd)))
        return NULL;

    struct stat st;
    int exists = (stat(db_path, &st) == 0);

    for (int i = 0; i < SQL_CACHE_SLOTS; i++) {
        sql_slot *s = &sql_cache[i];
        if (s->db && strcmp(s->path, db_path) == 0 && strcmp(s->cwd, cwd) == 0) {
            if (exists && s->dev == st.st_dev && s->ino == st.st_ino) {
                s->lru = ++sql_lru_clock;
                sqlite3_busy_timeout(s->db, timeout_ms);
                return s;
            }
            sql_slot_close(s);
        }
    }

    int victim = -1;
    for (int i = 0; i < SQL_CACHE_SLOTS; i++) {
        if (!sql_cache[i].db) {
            victim = i;
            break;
        }
    }
    if (victim < 0) {
        victim = 0;
        for (int i = 1; i < SQL_CACHE_SLOTS; i++)
            if (sql_cache[i].lru < sql_cache[victim].lru)
                victim = i;
        sql_slot_close(&sql_cache[victim]);
    }

    sqlite3 *db = NULL;
    int rc = sqlite3_open_v2(db_path, &db, SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE, NULL);
    if (rc != SQLITE_OK || !db) {
        if (db)
            sqlite3_close(db);
        return NULL;
    }
    sqlite3_busy_timeout(db, timeout_ms);
    if (stat(db_path, &st) != 0) {
        sqlite3_close(db);
        return NULL;
    }
    sql_slot *s = &sql_cache[victim];
    s->db = db;
    s->dev = st.st_dev;
    s->ino = st.st_ino;
    snprintf(s->path, sizeof(s->path), "%s", db_path);
    snprintf(s->cwd, sizeof(s->cwd), "%s", cwd);
    s->lru = ++sql_lru_clock;
    return s;
}

static FILE *try_fast_sqlite(const char *command, const char *mode) {
    if (!mode || mode[0] != 'r')
        return NULL;
    int timeout_ms = 5000;
    char sep[16];
    char db_path[512];
    fast_buf sql;
    fb_init(&sql);
    if (!parse_sqlite_cmd(command, &timeout_ms, sep, sizeof(sep), db_path, sizeof(db_path), &sql)) {
        fb_free(&sql);
        return NULL;
    }

    sql_slot *slot = sql_cache_acquire(db_path, timeout_ms);
    if (!slot) {
        fb_free(&sql);
        return NULL;
    }
    sqlite3 *db = slot->db;
    size_t sep_len = strlen(sep);

    fast_buf out;
    fb_init(&out);
    const char *tail = sql.data ? sql.data : "";
    int wrote_outside_txn = 0;
    int evict_handle = 0;
    int failed = 0;
    char err_msg[256] = "";

    while (*tail) {
        while (*tail && sql_is_ascii_space((unsigned char)*tail))
            tail++;
        if (!*tail)
            break;

        if (sql_starts_kw_ci(tail, "PRAGMA") || sql_starts_kw_ci(tail, "ATTACH") ||
            sql_starts_kw_ci(tail, "DETACH") || sql_starts_kw_ci(tail, "VACUUM"))
            evict_handle = 1;

        sqlite3_stmt *stmt = NULL;
        const char *next_tail = NULL;
        int rc = sqlite3_prepare_v2(db, tail, -1, &stmt, &next_tail);
        if (rc != SQLITE_OK) {
            snprintf(err_msg, sizeof(err_msg), "Error: %s\n", sqlite3_errmsg(db));
            failed = 1;
            break;
        }
        if (!stmt) {
            if (!next_tail || next_tail == tail)
                break;
            tail = next_tail;
            continue;
        }

        int is_ro = sqlite3_stmt_readonly(stmt);
        int ncols = sqlite3_column_count(stmt);
        for (;;) {
            rc = sqlite3_step(stmt);
            if (rc == SQLITE_ROW) {
                for (int c = 0; c < ncols; c++) {
                    if (c > 0)
                        fb_append(&out, sep, sep_len);
                    if (sqlite3_column_type(stmt, c) != SQLITE_NULL) {
                        const unsigned char *txt = sqlite3_column_text(stmt, c);
                        int nbytes = sqlite3_column_bytes(stmt, c);
                        if (txt && nbytes > 0)
                            fb_append(&out, (const char *)txt, (size_t)nbytes);
                    }
                }
                fb_append_c(&out, '\n');
                if (out.oom) {
                    failed = 1;
                    break;
                }
            } else if (rc == SQLITE_DONE) {
                break;
            } else {
                snprintf(err_msg, sizeof(err_msg), "Error: %s\n", sqlite3_errmsg(db));
                failed = 1;
                break;
            }
        }
        int fin_rc = sqlite3_finalize(stmt);
        if (!failed && fin_rc != SQLITE_OK) {
            snprintf(err_msg, sizeof(err_msg), "Error: %s\n", sqlite3_errmsg(db));
            failed = 1;
        }
        if (failed)
            break;
        if (!is_ro && sqlite3_get_autocommit(db) != 0)
            wrote_outside_txn = 1;
        if (!next_tail || next_tail == tail)
            break;
        tail = next_tail;
    }

    fb_free(&sql);

    if (failed) {
        if (!sqlite3_get_autocommit(db))
            sqlite3_exec(db, "ROLLBACK;", NULL, NULL, NULL);
        sql_slot_close(slot);
        if (!wrote_outside_txn && !out.oom) {
            /* Safe rollback / no prior committed write: fall back to real sqlite3 CLI so error text
             * and exit code are 100% byte-for-byte identical. */
            fb_free(&out);
            return NULL;
        }
        if (out.oom) {
            fb_free(&out);
            return NULL;
        }
        if (err_msg[0])
            fb_append_str(&out, err_msg);
        fb_append_str(&out, "__ttv3_rc__=1\n");
        if (out.oom) {
            fb_free(&out);
            return NULL;
        }
        return fast_stream_open(out.data, out.len, 0);
    }

    /* Never leak an unclosed transaction or session-mutating PRAGMA/ATTACH into cached handles. */
    if (!sqlite3_get_autocommit(db)) {
        sqlite3_exec(db, "ROLLBACK;", NULL, NULL, NULL);
        evict_handle = 1;
    }
    if (evict_handle)
        sql_slot_close(slot);

    fb_append_str(&out, "__ttv3_rc__=0\n");
    if (out.oom) {
        fb_free(&out);
        return NULL;
    }
    return fast_stream_open(out.data, out.len, 0);
}

/* ---- T3.3 common sandbox readonly/idempotent command builtins ---- */

static int parse_safe_path_token(const char *p, char *out, size_t out_sz, const char **end_out) {
    char quote = 0;
    if (*p == '\'' || *p == '"') {
        quote = *p++;
    }
    size_t len = 0;
    while (*p && (quote ? (*p != quote) : (*p != ' ' && *p != ';'))) {
        unsigned char c = (unsigned char)*p;
        if (!sql_safe_path_char(c) || len + 1 >= out_sz)
            return 0;
        out[len++] = *p++;
    }
    if (len == 0 || out[0] == '-')
        return 0;
    out[len] = '\0';
    if (quote) {
        if (*p != quote)
            return 0;
        p++;
    }
    *end_out = p;
    return 1;
}

static int mkdir_p_path(const char *path) {
    char tmp[512];
    size_t len = strlen(path);
    if (len == 0 || len >= sizeof(tmp))
        return -1;
    memcpy(tmp, path, len + 1);
    while (len > 1 && tmp[len - 1] == '/')
        tmp[--len] = '\0';
    for (size_t i = 1; i < len; i++) {
        if (tmp[i] == '/') {
            tmp[i] = '\0';
            if (mkdir(tmp, 0777) != 0) {
                if (errno != EEXIST)
                    return -1;
                struct stat st;
                if (stat(tmp, &st) != 0 || !S_ISDIR(st.st_mode))
                    return -1;
            }
            tmp[i] = '/';
        }
    }
    if (mkdir(tmp, 0777) != 0) {
        if (errno != EEXIST)
            return -1;
        struct stat st;
        if (stat(tmp, &st) != 0 || !S_ISDIR(st.st_mode))
            return -1;
    }
    return 0;
}

static char self_patch_cache[256];
static int self_patch_cached = 0;

static int scan_patch_file(const char *path, fast_buf *out) {
    static const char needle[] = "TTV3-PATCH prompt-whole-line ";
    const size_t nlen = sizeof(needle) - 1;
    int fd = open(path, O_RDONLY);
    if (fd < 0)
        return 0;
    struct stat st;
    if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_size <= 0 || st.st_size > 64 * 1024 * 1024) {
        close(fd);
        return 0;
    }
    size_t sz = (size_t)st.st_size;
    char *data = malloc(sz);
    if (!data) {
        close(fd);
        return -1;
    }
    size_t got = 0;
    while (got < sz) {
        ssize_t r = read(fd, data + got, sz - got);
        if (r <= 0)
            break;
        got += (size_t)r;
    }
    close(fd);

    size_t i = 0;
    while (i + nlen <= got) {
        const char *hit = memchr(data + i, needle[0], got - i - nlen + 1);
        if (!hit)
            break;
        size_t pos = (size_t)(hit - data);
        if (memcmp(data + pos, needle, nlen) == 0) {
            size_t j = pos + nlen;
            while (j < got && data[j] >= '0' && data[j] <= '9')
                j++;
            fb_append(out, data + pos, j - pos);
            fb_append_c(out, '\n');
            i = j;
        } else {
            i = pos + 1;
        }
    }
    free(data);
    return out->oom ? -1 : 1;
}

typedef struct {
    char **items;
    size_t count;
    size_t cap;
    int oom;
    int non_ascii;
} str_vec;

static void sv_free(str_vec *v) {
    for (size_t i = 0; i < v->count; i++)
        free(v->items[i]);
    free(v->items);
    v->items = NULL;
    v->count = 0;
    v->cap = 0;
}

static void sv_push(str_vec *v, const char *s, size_t n) {
    if (v->oom || v->non_ascii)
        return;
    if (v->count == v->cap) {
        size_t ncap = v->cap ? v->cap * 2 : 32;
        char **p = realloc(v->items, ncap * sizeof(char *));
        if (!p) {
            v->oom = 1;
            return;
        }
        v->items = p;
        v->cap = ncap;
    }
    char *copy = malloc(n + 1);
    if (!copy) {
        v->oom = 1;
        return;
    }
    for (size_t i = 0; i < n; i++) {
        unsigned char c = (unsigned char)s[i];
        if (c >= 0x80) {
            free(copy);
            v->non_ascii = 1;
            return;
        }
        if (c >= 'A' && c <= 'Z')
            c = (unsigned char)(c - 'A' + 'a');
        copy[i] = (char)c;
    }
    copy[n] = '\0';
    v->items[v->count++] = copy;
}

static int sv_cmp(const void *a, const void *b) {
    return strcmp(*(const char *const *)a, *(const char *const *)b);
}

static void find_tin_walk(const char *dir_path, int depth, str_vec *vec) {
    if (depth > 16 || vec->oom || vec->non_ascii)
        return;
    DIR *dp = opendir(dir_path);
    if (!dp)
        return;
    struct dirent *de;
    char child[1024];
    while ((de = readdir(dp)) != NULL) {
        if (strcmp(de->d_name, ".") == 0 || strcmp(de->d_name, "..") == 0)
            continue;
        int k = snprintf(child, sizeof(child), "%s/%s", dir_path, de->d_name);
        if (k < 0 || (size_t)k >= sizeof(child))
            continue;
        struct stat st;
        if (lstat(child, &st) != 0)
            continue;
        if (S_ISDIR(st.st_mode)) {
            find_tin_walk(child, depth + 1, vec);
        } else if (S_ISREG(st.st_mode)) {
            size_t nlen = strlen(de->d_name);
            if (nlen >= 4 && strcmp(de->d_name + nlen - 4, ".tin") == 0)
                sv_push(vec, de->d_name, nlen - 4);
        }
    }
    closedir(dp);
}

static FILE *fast_open_str(const char *s, int exit_code) {
    size_t len = strlen(s);
    char *copy = malloc(len + 1);
    if (!copy)
        return NULL;
    memcpy(copy, s, len + 1);
    return fast_stream_open(copy, len, exit_code);
}

static FILE *try_fast_builtin_popen(const char *command, const char *mode) {
    if (!command || !mode || mode[0] != 'r')
        return NULL;

    /* 1. tmux display -p '...' 2>/dev/null outside any real tmux session (PTY mode) */
    if (getenv("TMUX") == NULL && getenv("TMUX_PANE") == NULL) {
        static const char tmux_pfx[] = "tmux display -p '";
        static const char tmux_sfx[] = "' 2>/dev/null";
        size_t clen = strlen(command);
        if (clen > sizeof(tmux_pfx) + sizeof(tmux_sfx) - 2 &&
            strncmp(command, tmux_pfx, sizeof(tmux_pfx) - 1) == 0 &&
            strcmp(command + clen - (sizeof(tmux_sfx) - 1), tmux_sfx) == 0) {
            const char *inner = command + sizeof(tmux_pfx) - 1;
            const char *end = command + clen - (sizeof(tmux_sfx) - 1);
            if (memchr(inner, '\'', (size_t)(end - inner)) == NULL)
                return fast_open_str("", 0);
        }
    }

    /* 2. TTV3-PATCH binary probe (pkg/pkg_prompt_early.tin:32,34 public forms) */
    static const char pe_self[] =
        "LC_ALL=C grep -ao 'TTV3-PATCH prompt-whole-line [0-9]*' /proc/$PPID/exe </dev/null 2>/dev/null || "
        "ps -o comm= -p $PPID | grep '^/' | xargs grep -ao 'TTV3-PATCH prompt-whole-line [0-9]*' 2>/dev/null";
    if (strcmp(command, pe_self) == 0) {
        if (!self_patch_cached) {
            char exe[1024];
            uint32_t esz = (uint32_t)sizeof(exe);
            if (_NSGetExecutablePath(exe, &esz) != 0)
                return NULL;
            fast_buf tmp;
            fb_init(&tmp);
            if (scan_patch_file(exe, &tmp) < 0 || tmp.len >= sizeof(self_patch_cache)) {
                fb_free(&tmp);
                return NULL;
            }
            if (tmp.data && tmp.len > 0)
                memcpy(self_patch_cache, tmp.data, tmp.len + 1);
            else
                self_patch_cache[0] = '\0';
            fb_free(&tmp);
            self_patch_cached = 1;
        }
        return fast_open_str(self_patch_cache, 0);
    }
    static const char pe_file_pfx[] = "LC_ALL=C grep -ao 'TTV3-PATCH prompt-whole-line [0-9]*' '";
    static const char pe_file_sfx[] = "' </dev/null 2>/dev/null";
    if (strncmp(command, pe_file_pfx, sizeof(pe_file_pfx) - 1) == 0) {
        size_t clen = strlen(command);
        if (clen > sizeof(pe_file_pfx) + sizeof(pe_file_sfx) - 2 &&
            strcmp(command + clen - (sizeof(pe_file_sfx) - 1), pe_file_sfx) == 0) {
            size_t plen = clen - (sizeof(pe_file_pfx) - 1) - (sizeof(pe_file_sfx) - 1);
            if (plen > 0 && plen < 512) {
                char path[512];
                const char *src = command + sizeof(pe_file_pfx) - 1;
                int ok = 1;
                for (size_t i = 0; i < plen; i++) {
                    if (!sql_safe_path_char((unsigned char)src[i])) {
                        ok = 0;
                        break;
                    }
                    path[i] = src[i];
                }
                if (ok) {
                    path[plen] = '\0';
                    fast_buf out;
                    fb_init(&out);
                    int sres = scan_patch_file(path, &out);
                    if (sres < 0) {
                        fb_free(&out);
                        return NULL;
                    }
                    if (!out.data)
                        return fast_open_str("", 1);
                    return fast_stream_open(out.data, out.len, out.len > 0 ? 0 : 1);
                }
            }
        }
    }

    /* 3. mkdir -p <path>; echo 1 */
    static const char mkdir_pfx[] = "mkdir -p ";
    if (strncmp(command, mkdir_pfx, sizeof(mkdir_pfx) - 1) == 0) {
        char path[512];
        const char *rest = NULL;
        if (parse_safe_path_token(command + sizeof(mkdir_pfx) - 1, path, sizeof(path), &rest) &&
            strcmp(rest, "; echo 1") == 0) {
            if (mkdir_p_path(path) == 0)
                return fast_open_str("1\n", 0);
        }
    }

    /* 4. test -f '<path>' && echo 1 || echo 0 */
    static const char test_f_pfx[] = "test -f ";
    if (strncmp(command, test_f_pfx, sizeof(test_f_pfx) - 1) == 0) {
        char path[512];
        const char *rest = NULL;
        if (parse_safe_path_token(command + sizeof(test_f_pfx) - 1, path, sizeof(path), &rest) &&
            strcmp(rest, " && echo 1 || echo 0") == 0) {
            struct stat st;
            int exists = (stat(path, &st) == 0 && S_ISREG(st.st_mode));
            return fast_open_str(exists ? "1\n" : "0\n", 0);
        }
    }

    /* 5. test -s "<path>" && printf 'OK\n' || printf 'ERROR\n' */
    static const char test_s_pfx[] = "test -s ";
    if (strncmp(command, test_s_pfx, sizeof(test_s_pfx) - 1) == 0) {
        char path[512];
        const char *rest = NULL;
        if (parse_safe_path_token(command + sizeof(test_s_pfx) - 1, path, sizeof(path), &rest) &&
            strcmp(rest, " && printf 'OK\\n' || printf 'ERROR\\n'") == 0) {
            struct stat st;
            int nonempty = (stat(path, &st) == 0 && st.st_size > 0);
            return fast_open_str(nonempty ? "OK\n" : "ERROR\n", 0);
        }
    }

    /* 6. printf '%s\n' "$TTV3_SESSION" (pkg/pkg_session_end.tin:35) */
    if (strcmp(command, "printf '%s\\n' \"$TTV3_SESSION\"") == 0) {
        const char *v = getenv("TTV3_SESSION");
        fast_buf out;
        fb_init(&out);
        if (v && *v)
            fb_append_str(&out, v);
        fb_append_c(&out, '\n');
        if (out.oom) {
            fb_free(&out);
            return NULL;
        }
        return fast_stream_open(out.data, out.len, 0);
    }

    /* 7. core/state_conf.tin when ./state.conf is absent (v2 checks -f and honors env overrides
     *    with exit 0; legacy forms abort POSIX /bin/sh on missing '.' special builtin with empty
     *    stdout and exit 1; when ./state.conf exists, fall back to sh) */
    static const char state_conf_cmd_v2[] =
        "_sr=\"$TTV3_STATE_ROOT\"; _ui=\"$TTV3_UI\"; "
        "if [ -f ./state.conf ]; then . ./state.conf 2>/dev/null; fi; "
        "if [ -n \"$_sr\" ]; then TTV3_STATE_ROOT=\"$_sr\"; fi; "
        "if [ -z \"$TTV3_STATE_ROOT\" ]; then TTV3_STATE_ROOT=./.state; fi; "
        "if [ -n \"$_ui\" ]; then TTV3_UI=\"$_ui\"; "
        "elif [ \"$TTV3_UI\" = \"0\" ] && [ -n \"$TTV3_SESSION\" ] && [ -n \"$TTV3_UI_SESSIONS\" ]; then "
        "case \" $(printf '%s' \"$TTV3_UI_SESSIONS\" | tr ',:' '  ') \" in *\" $TTV3_SESSION \"*) TTV3_UI=1 ;; esac; fi; "
        "printf '%s\\n%s\\n' \"$TTV3_STATE_ROOT\" \"$TTV3_UI\"";
    static const char state_conf_cmd[] =
        "_ui=\"$TTV3_UI\"; . ./state.conf 2>/dev/null; "
        "if [ -z \"$TTV3_STATE_ROOT\" ]; then TTV3_STATE_ROOT=./.state; fi; "
        "if [ -n \"$_ui\" ]; then TTV3_UI=\"$_ui\"; "
        "elif [ \"$TTV3_UI\" = \"0\" ] && [ -n \"$TTV3_SESSION\" ] && [ -n \"$TTV3_UI_SESSIONS\" ]; then "
        "case \" $(printf '%s' \"$TTV3_UI_SESSIONS\" | tr ',:' '  ') \" in *\" $TTV3_SESSION \"*) TTV3_UI=1 ;; esac; fi; "
        "printf '%s\\n%s\\n' \"$TTV3_STATE_ROOT\" \"$TTV3_UI\"";
    static const char state_conf_cmd_legacy[] =
        ". ./state.conf 2>/dev/null; if [ -z \"$TTV3_STATE_ROOT\" ]; then TTV3_STATE_ROOT=./.state; fi; "
        "printf '%s\\n%s\\n' \"$TTV3_STATE_ROOT\" \"$TTV3_UI\"";
    if (strcmp(command, state_conf_cmd_v2) == 0) {
        struct stat st;
        if (stat("./state.conf", &st) != 0 && errno == ENOENT) {
            const char *sr = getenv("TTV3_STATE_ROOT");
            const char *ui = getenv("TTV3_UI");
            fast_buf out;
            fb_init(&out);
            fb_append_str(&out, (sr && *sr) ? sr : "./.state");
            fb_append_c(&out, '\n');
            if (ui && *ui)
                fb_append_str(&out, ui);
            fb_append_c(&out, '\n');
            if (out.oom) {
                fb_free(&out);
                return NULL;
            }
            return fast_stream_open(out.data, out.len, 0);
        }
    } else if (strcmp(command, state_conf_cmd) == 0 || strcmp(command, state_conf_cmd_legacy) == 0) {
        struct stat st;
        if (stat("./state.conf", &st) != 0 && errno == ENOENT)
            return fast_open_str("", 1);
    }

    /* 8. find "<dir>" -type f -name '*.tin' ... | sed (basename & strip .tin) | tr A-Z a-z | sort -u */
    static const char find_pfx[] = "find ";
    static const char find_sfx[] =
        " -type f -name '*.tin' 2>/dev/null | sed 's#.*/##' | sed 's/[.]tin$//' | tr 'A-Z' 'a-z' | sort -u";
    if (strncmp(command, find_pfx, sizeof(find_pfx) - 1) == 0) {
        char dir[512];
        const char *rest = NULL;
        if (parse_safe_path_token(command + sizeof(find_pfx) - 1, dir, sizeof(dir), &rest) &&
            strcmp(rest, find_sfx) == 0) {
            struct stat st;
            if (lstat(dir, &st) != 0) {
                if (errno == ENOENT)
                    return fast_open_str("", 0);
                return NULL;
            }
            if (S_ISLNK(st.st_mode))
                return NULL;
            if (!S_ISDIR(st.st_mode))
                return fast_open_str("", 0);
            str_vec vec = {0};
            find_tin_walk(dir, 0, &vec);
            if (vec.oom || vec.non_ascii) {
                sv_free(&vec);
                return NULL;
            }
            if (vec.count > 1)
                qsort(vec.items, vec.count, sizeof(char *), sv_cmp);
            fast_buf out;
            fb_init(&out);
            for (size_t i = 0; i < vec.count; i++) {
                if (i > 0 && strcmp(vec.items[i], vec.items[i - 1]) == 0)
                    continue;
                fb_append_str(&out, vec.items[i]);
                fb_append_c(&out, '\n');
            }
            sv_free(&vec);
            if (out.oom) {
                fb_free(&out);
                return NULL;
            }
            if (!out.data)
                return fast_open_str("", 0);
            return fast_stream_open(out.data, out.len, 0);
        }
    }

    return NULL;
}

/* Returns >= 0 (wait status) if handled in-process, -1 to fall back to real system(). */
static int try_fast_builtin_system(const char *command) {
    if (!command)
        return -1;

    /* mkdir -p <path> */
    static const char mkdir_pfx[] = "mkdir -p ";
    if (strncmp(command, mkdir_pfx, sizeof(mkdir_pfx) - 1) == 0) {
        char path[512];
        const char *rest = NULL;
        if (parse_safe_path_token(command + sizeof(mkdir_pfx) - 1, path, sizeof(path), &rest) && *rest == '\0') {
            if (mkdir_p_path(path) == 0)
                return 0;
        }
    }

    /* rm -f <path> */
    static const char rm_pfx[] = "rm -f ";
    if (strncmp(command, rm_pfx, sizeof(rm_pfx) - 1) == 0) {
        char path[512];
        const char *rest = NULL;
        if (parse_safe_path_token(command + sizeof(rm_pfx) - 1, path, sizeof(path), &rest) && *rest == '\0') {
            fast_sqlite_flush_all();
            if (unlink(path) == 0 || errno == ENOENT)
                return 0;
        }
    }

    return -1;
}

/* ---- T3.1 cov.log write-once dedup + persistent fd ---- */
#define COV_BITS_MAX 65536
static int cov_fd = -1;
static char cov_path_buf[512];
static uint64_t cov_seen[COV_BITS_MAX / 64];
static char cov_partial[64];
static size_t cov_partial_len = 0;

static void cov_write_raw(const char *s, size_t n) {
    if (cov_fd < 0 || n == 0)
        return;
    while (n > 0) {
        ssize_t w = write(cov_fd, s, n);
        if (w <= 0)
            break;
        s += (size_t)w;
        n -= (size_t)w;
    }
}

static void cov_emit_line(const char *s, size_t n) {
    size_t clean = n;
    if (clean > 0 && s[clean - 1] == '\r')
        clean--;
    if (clean > 0 && clean <= 10) {
        unsigned long val = 0;
        int all_digits = 1;
        for (size_t i = 0; i < clean; i++) {
            unsigned char c = (unsigned char)s[i];
            if (c < '0' || c > '9') {
                all_digits = 0;
                break;
            }
            val = val * 10 + (unsigned long)(c - '0');
        }
        if (all_digits && val < COV_BITS_MAX) {
            uint64_t mask = 1ULL << (val & 63);
            if (cov_seen[val >> 6] & mask)
                return;
            cov_seen[val >> 6] |= mask;
            char out[16];
            memcpy(out, s, clean);
            out[clean] = '\n';
            cov_write_raw(out, clean + 1);
            return;
        }
    }
    cov_write_raw(s, n);
    cov_write_raw("\n", 1);
}

static int cov_writefn(void *cookie, const char *buf, int len) {
    (void)cookie;
    if (len <= 0 || cov_fd < 0)
        return len;
    size_t i = 0, total = (size_t)len;
    while (i < total) {
        const char *nl = memchr(buf + i, '\n', total - i);
        if (cov_partial_len == 0 && nl != NULL) {
            size_t line_len = (size_t)(nl - (buf + i));
            cov_emit_line(buf + i, line_len);
            i += line_len + 1;
            continue;
        }
        size_t chunk = nl ? (size_t)(nl - (buf + i)) : (total - i);
        if (cov_partial_len + chunk < sizeof(cov_partial)) {
            memcpy(cov_partial + cov_partial_len, buf + i, chunk);
            cov_partial_len += chunk;
            if (nl) {
                cov_emit_line(cov_partial, cov_partial_len);
                cov_partial_len = 0;
                i += chunk + 1;
            } else {
                i = total;
            }
        } else {
            if (cov_partial_len > 0) {
                cov_write_raw(cov_partial, cov_partial_len);
                cov_partial_len = 0;
            }
            cov_write_raw(buf + i, chunk + (nl ? 1 : 0));
            i += chunk + (nl ? 1 : 0);
        }
    }
    return len;
}

static int cov_closefn(void *cookie) {
    (void)cookie;
    if (cov_partial_len > 0 && cov_fd >= 0) {
        cov_emit_line(cov_partial, cov_partial_len);
        cov_partial_len = 0;
    }
    return 0;
}

static void cov_fini(void) {
    if (cov_fd >= 0) {
        if (cov_partial_len > 0) {
            cov_emit_line(cov_partial, cov_partial_len);
            cov_partial_len = 0;
        }
        close(cov_fd);
        cov_fd = -1;
    }
}

static int is_cov_log_path(const char *path) {
    if (!path)
        return 0;
    if (strcmp(path, "../cov.log") == 0 || strcmp(path, "cov.log") == 0)
        return 1;
    size_t n = strlen(path);
    return n >= 8 && strcmp(path + n - 8, "/cov.log") == 0;
}

__attribute__((noreturn, format(printf, 1, 2))) static void die(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    fputs("tte logicalclock: ", stderr);
    vfprintf(stderr, fmt, ap);
    fputc('\n', stderr);
    va_end(ap);
    _exit(70);
}

/* ---- cost probe rows (task 10-23-fh-runtime-cost, design §1.2) ----
 * The same writer is in e2e/fakeclock/logicalclock.c and e2e/probe/costprobe.c (each build stays
 * one file; e2e/selftest/test_probe.py checks that both emit the same rows). One JSONL row per
 * event, written with one write() to an O_APPEND file: a crash keeps the rows written so far. */

#define PROBE_CMD_MAX 300 /* bytes of a child's command kept in its row */
#define PROBE_ROW_MAX 2400
#define PROBE_OPEN_MAX 8 /* popen streams open at once (a #SCRIPT line may run another #SCRIPT) */
#define PROBE_MARK ": tte-probe-mark "

static int probe_fd = -1; /* TTE_PROBE_LOG, opened by the constructor; -1 = off */
static pid_t probe_pid;   /* rows only from the process that loaded the library */

static struct {
    FILE *f;
    uint64_t n;
    int64_t t0;
    char cmd[PROBE_CMD_MAX + 1];
} probe_open[PROBE_OPEN_MAX];

typedef struct {
    char b[PROBE_ROW_MAX];
    size_t n;
} probe_row;

static int probe_on(void) {
    return probe_fd >= 0 && getpid() == probe_pid;
}

static int64_t probe_mono_us(void) {
    return (int64_t)(clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / 1000);
}

static int64_t probe_ru_us(int who) {
    struct rusage ru;
    if (getrusage(who, &ru) != 0)
        return -1;
    return (int64_t)ru.ru_utime.tv_sec * 1000000 + ru.ru_utime.tv_usec + (int64_t)ru.ru_stime.tv_sec * 1000000 +
           ru.ru_stime.tv_usec;
}

__attribute__((format(printf, 2, 3))) static void pr_fmt(probe_row *r, const char *fmt, ...) {
    va_list ap;
    size_t room = PROBE_ROW_MAX - 3 - r->n; /* "}\n" and a spare byte stay free */
    int k;
    va_start(ap, fmt);
    k = vsnprintf(r->b + r->n, room, fmt, ap);
    va_end(ap);
    if (k > 0)
        r->n += (size_t)k < room ? (size_t)k : room - 1;
}

/* ,"key":"<at most max bytes of s, JSON-escaped>" (bytes >= 0x80 are copied: the reader decodes
 * UTF-8 with replacement, as a cut may split a sequence) */
static void pr_str(probe_row *r, const char *key, const char *s, size_t max) {
    pr_fmt(r, ",\"%s\":\"", key);
    for (size_t i = 0; s && s[i] && i < max && r->n < PROBE_ROW_MAX - 12; i++) {
        unsigned char c = (unsigned char)s[i];
        if (c == '"' || c == '\\') {
            r->b[r->n++] = '\\';
            r->b[r->n++] = (char)c;
        } else if (c < 0x20) {
            r->n += (size_t)snprintf(r->b + r->n, 7, "\\u%04x", c);
        } else {
            r->b[r->n++] = (char)c;
        }
    }
    r->b[r->n++] = '"';
}

static void pr_emit(probe_row *r) {
    int err = errno;
    r->b[r->n++] = '}';
    r->b[r->n++] = '\n';
    if (write(probe_fd, r->b, r->n) < 0) { /* the log is gone: stop logging, never fail tt++ */
        probe_fd = -1;
    }
    errno = err;
}

static void probe_init(void) {
    const char *path = getenv("TTE_PROBE_LOG");
    probe_pid = getpid();
    if (path && *path) {
        probe_fd = open(path, O_WRONLY | O_APPEND | O_CREAT | O_CLOEXEC, 0644);
        if (probe_fd < 0)
            die("cannot open probe log %s: %s", path, strerror(errno));
    }
    unsetenv("TTE_PROBE_LOG");
}

static void probe_child_row(const char *via, uint64_t n, const char *cmd, int64_t t0, int64_t lt_us) {
    probe_row r = {.n = 0};
    pr_fmt(&r, "{\"k\":\"child\",\"n\":%llu,\"via\":\"%s\"", (unsigned long long)n, via);
    pr_str(&r, "cmd", cmd, PROBE_CMD_MAX);
    pr_fmt(&r, ",\"real_us\":%lld", (long long)(probe_mono_us() - t0));
    if (lt_us >= 0)
        pr_fmt(&r, ",\"lt_us\":%lld", (long long)lt_us);
    pr_emit(&r);
}

static void probe_read_row(const char *path, int64_t lt_us) {
    probe_row r = {.n = 0};
    pr_fmt(&r, "{\"k\":\"read\"");
    pr_str(&r, "path", path, 1024);
    if (lt_us >= 0)
        pr_fmt(&r, ",\"lt_us\":%lld", (long long)lt_us);
    pr_emit(&r);
}

/* ": tte-probe-mark <name> <begin|end> <run>": a snapshot, no child (design.md §1.2 as built) */
static int probe_is_mark(const char *command) {
    return command && strncmp(command, PROBE_MARK, sizeof(PROBE_MARK) - 1) == 0;
}

static void probe_mark_row(const char *command) {
    char name[64] = "?", phase[16] = "?";
    long long run = -1;
    probe_row r = {.n = 0};
    int64_t self = probe_ru_us(RUSAGE_SELF), child = probe_ru_us(RUSAGE_CHILDREN);
    sscanf(command + sizeof(PROBE_MARK) - 1, "%63s %15s %lld", name, phase, &run);
    pr_fmt(&r, "{\"k\":\"mark\"");
    pr_str(&r, "name", name, sizeof(name));
    pr_str(&r, "phase", phase, sizeof(phase));
    pr_fmt(&r, ",\"run\":%lld,\"ru_self_us\":%lld,\"ru_child_us\":%lld,\"real_us\":%lld", run, (long long)self,
           (long long)child, (long long)probe_mono_us());
    pr_emit(&r);
}

static void probe_exit_row(void) {
    struct rusage ru;
    probe_row r = {.n = 0};
    long long maxrss = getrusage(RUSAGE_SELF, &ru) == 0 ? (long long)ru.ru_maxrss : -1;
    pr_fmt(&r, "{\"k\":\"exit\",\"ru_self_us\":%lld,\"ru_child_us\":%lld,\"maxrss\":%lld",
           (long long)probe_ru_us(RUSAGE_SELF), (long long)probe_ru_us(RUSAGE_CHILDREN), maxrss);
    pr_emit(&r);
}

static int probe_is_tin(const char *path, const char *mode) {
    size_t len = path ? strlen(path) : 0;
    return mode && mode[0] == 'r' && len >= 4 && strcmp(path + len - 4, ".tin") == 0;
}

/* a popen stream to report at its pclose */
static void probe_popened(FILE *f, uint64_t n, const char *cmd, int64_t t0) {
    for (int i = 0; i < PROBE_OPEN_MAX; i++)
        if (!probe_open[i].f) {
            probe_open[i].f = f;
            probe_open[i].n = n;
            probe_open[i].t0 = t0;
            snprintf(probe_open[i].cmd, sizeof(probe_open[i].cmd), "%s", cmd ? cmd : "");
            return;
        }
}

static void probe_pclosed(FILE *f, int64_t lt_us) {
    for (int i = 0; i < PROBE_OPEN_MAX; i++)
        if (probe_open[i].f == f) {
            probe_child_row("popen", probe_open[i].n, probe_open[i].cmd, probe_open[i].t0, lt_us);
            probe_open[i].f = NULL;
            return;
        }
}

__attribute__((constructor)) static void lc_init(void) {
    const char *path = getenv("TTE_CLOCK_FILE");
    struct stat st;
    int fd;
    void *p;

    if (!path || !*path)
        die("TTE_CLOCK_FILE is not set");
    fd = open(path, O_RDWR);
    if (fd < 0)
        die("cannot open clock file %s: %s", path, strerror(errno));
    if (fstat(fd, &st) != 0)
        die("cannot stat clock file %s: %s", path, strerror(errno));
    if (st.st_size != LC_SIZE)
        die("clock file %s: size %lld, expected %d", path, (long long)st.st_size, LC_SIZE);
    p = mmap(NULL, LC_SIZE, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd); /* the interposing image binds to the real close */
    if (p == MAP_FAILED)
        die("cannot map clock file %s: %s", path, strerror(errno));
    map = p;
    if (LOAD(map->magic) != LC_MAGIC || LOAD(map->version) != LC_VERSION || LOAD(map->nslots) != LC_NSLOTS)
        die("clock file %s: bad header (magic, version or slot count)", path);
    tt_pid = getpid();
    fast_cov_on = env_flag_enabled("TTE_FAST_COV");
    fast_sqlite_on = env_flag_enabled("TTE_FAST_SQLITE");
    fast_builtins_on = env_flag_enabled("TTE_FAST_BUILTINS");
    probe_init();
    /* Children of tt++ (#SCRIPT / #SYSTEM via /bin/sh, which purges DYLD_* anyway) must never load
     * the clock: a child's select would advance it and its exit would mark tt++ exited. */
    unsetenv("DYLD_INSERT_LIBRARIES");
    unsetenv("TTE_CLOCK_FILE");
}

/* exit() (quitmsg after cleanup_session closed the sockets): tt++ does no MUD I/O any more,
 * so the MUD may handle its last lines and EOF. A forked child calling exit() is not tt++. */
__attribute__((destructor)) static void lc_fini(void) {
    if (map && getpid() == tt_pid) {
        fast_sqlite_flush_all();
        cov_fini();
    }
    if (probe_on())
        probe_exit_row();
    if (map && getpid() == tt_pid)
        STORE(map->tt_parked, LC_TT_EXITED);
}

static void park(int64_t state) {
    STORE(map->tt_parked, state);
}

static int64_t logical_now(void) {
    return LOAD(map->logical_us);
}

/* ---- clock ---- */

static int lc_gettimeofday(struct timeval *tv, void *tz) {
    if (!map)
        return gettimeofday(tv, tz);
    if (tz) {
        struct timeval ignored;
        gettimeofday(&ignored, tz);
    }
    if (tv) {
        int64_t now = logical_now();
        tv->tv_sec = (time_t)(now / 1000000);
        tv->tv_usec = (suseconds_t)(now % 1000000);
    }
    return 0;
}

static time_t lc_time(time_t *out) {
    if (!map)
        return time(out);
    time_t t = (time_t)(logical_now() / 1000000);
    if (out)
        *out = t;
    return t;
}

/* ---- MUD connections ---- */

static int tracked(int fd) {
    return fd >= 0 && fd < FD_SETSIZE && fd_slot[fd] != 0;
}

static int is_mud(const struct sockaddr *addr) {
    int64_t port = LOAD(map->mud_port);
    if (!addr || port <= 0)
        return 0;
    if (addr->sa_family == AF_INET)
        return ntohs(((const struct sockaddr_in *)(const void *)addr)->sin_port) == port;
    if (addr->sa_family == AF_INET6)
        return ntohs(((const struct sockaddr_in6 *)(const void *)addr)->sin6_port) == port;
    return 0;
}

static void track(int fd) {
    struct sockaddr_storage local;
    socklen_t len = sizeof(local);
    int64_t port = 0;

    if (fd < 0 || fd >= FD_SETSIZE)
        die("MUD socket fd %d out of range", fd);
    if (fd_slot[fd] != 0)
        return;
    if (getsockname(fd, (struct sockaddr *)&local, &len) != 0)
        die("getsockname on MUD socket: %s", strerror(errno));
    if (local.ss_family == AF_INET)
        port = ntohs(((struct sockaddr_in *)&local)->sin_port);
    else if (local.ss_family == AF_INET6)
        port = ntohs(((struct sockaddr_in6 *)&local)->sin6_port);
    for (int i = 0; i < LC_NSLOTS; i++) {
        lc_slot *s = &map->slot[i];
        if (LOAD(s->port) != 0)
            continue;
        STORE(s->tt_out, 0);
        STORE(s->tt_in, 0);
        STORE(s->tt_open, 1);
        STORE(s->port, port); /* last: the harness finds the slot by port */
        fd_slot[fd] = (uint8_t)(i + 1);
        slot_fd[i] = fd + 1;
        return;
    }
    die("more than %d MUD connections", LC_NSLOTS);
}

static void unpend(int fd) {
    if (fd >= 0 && fd < FD_SETSIZE && fd_pending[fd]) {
        fd_pending[fd] = 0;
        npending--;
    }
}

/* A pending non-blocking connect that has completed takes its slot now. Still in progress
 * or failed: it stays pending until tt++ closes it (a refused attempt never takes a slot). */
static void resolve(int fd) {
    struct sockaddr_storage peer;
    socklen_t len = sizeof(peer);

    if (fd < 0 || fd >= FD_SETSIZE || !fd_pending[fd])
        return;
    if (getpeername(fd, (struct sockaddr *)&peer, &len) != 0)
        return;
    unpend(fd);
    track(fd);
}

static void resolve_all(void) {
    for (int fd = 0; npending > 0 && fd < FD_SETSIZE; fd++)
        resolve(fd);
}

static int lc_connect(int fd, const struct sockaddr *addr, socklen_t len) {
    int rc = connect(fd, addr, len);
    int err = errno;
    if (map && is_mud(addr)) {
        if (rc == 0)
            track(fd);
        else if (err == EINPROGRESS && fd >= 0 && fd < FD_SETSIZE && !fd_pending[fd] && !tracked(fd)) {
            fd_pending[fd] = 1;
            npending++;
        }
    }
    errno = err;
    return rc;
}

static ssize_t lc_read(int fd, void *buf, size_t n) {
    ssize_t r;
    if (map && npending)
        resolve(fd);
    r = read(fd, buf, n);
    if (r > 0 && tracked(fd)) {
        lc_slot *s = &map->slot[fd_slot[fd] - 1];
        STORE(s->tt_in, s->tt_in + r);
    }
    return r;
}

/* Bytes written to a connection the MUD has closed draw a RST from its kernel. Whether tt++'s
 * next write already sees it (EPIPE, "Broken pipe") depended on real microseconds
 * (w3a_fight_pk_disconnect, 3 of 4 samples). Wait (real, bounded) until the RST has landed,
 * i.e. the TCP state is CLOSED, so the next write fails the same way in every run. */
#define LC_RST_WAIT_NS 1000000000L

static void wait_rst(int fd) {
    struct timespec poll = {0, LC_POLL_NS};
    for (long waited = 0; waited < LC_RST_WAIT_NS; waited += LC_POLL_NS) {
        struct tcp_connection_info info;
        socklen_t len = sizeof(info);
        if (getsockopt(fd, IPPROTO_TCP, TCP_CONNECTION_INFO, &info, &len) != 0 || info.tcpi_state == TCPS_CLOSED)
            return;
        nanosleep(&poll, NULL);
    }
}

static ssize_t lc_write(int fd, const void *buf, size_t n) {
    ssize_t r;
    int err;
    if (map && npending)
        resolve(fd);
    r = write(fd, buf, n);
    err = errno;
    if (r > 0 && tracked(fd)) {
        lc_slot *s = &map->slot[fd_slot[fd] - 1];
        STORE(s->tt_out, s->tt_out + r);
        if (LOAD(s->mud_open) == LC_MUD_CLOSED)
            wait_rst(fd);
    }
    errno = err;
    return r;
}

static int lc_close(int fd) {
    unpend(fd);
    if (tracked(fd)) {
        int i = fd_slot[fd] - 1;
        STORE(map->slot[i].tt_open, 0);
        slot_fd[i] = 0;
        fd_slot[fd] = 0;
    }
    return close(fd);
}

/* ---- child processes (perturbation, task 10-21-lclock-perturb) ---- */

static uint64_t splitmix64(uint64_t x) {
    x += 0x9E3779B97F4A7C15ULL;
    x = (x ^ (x >> 30)) * 0xBF58476D1CE4E5B9ULL;
    x = (x ^ (x >> 27)) * 0x94D049BB133111EBULL;
    return x ^ (x >> 31);
}

/* One #SCRIPT / #SYSTEM child: draw its cost (keyed by seed and call number, not a stream). */
static void charge_child(void) {
    int64_t seed, most;
    if (!map || getpid() != tt_pid)
        return;
    nchildren++;
    seed = LOAD(map->pert_seed);
    most = LOAD(map->script_max);
    if (seed == 0 || !(LOAD(map->pert_dims) & LC_PERT_SCRIPT) || most <= 0)
        return;
    debt_us += (int64_t)(splitmix64((uint64_t)seed ^ splitmix64(nchildren)) % (uint64_t)(most + 1)) * LC_PULSE_US;
}

static int64_t probe_lt(void) {
    return map ? logical_now() : -1;
}

static FILE *lc_popen(const char *command, const char *mode) {
    int64_t t0;
    FILE *f;
    charge_child();
    if (map && getpid() == tt_pid && !probe_on()) {
        if (fast_sqlite_on) {
            f = try_fast_sqlite(command, mode);
            if (f)
                return f;
        }
        if (fast_builtins_on) {
            f = try_fast_builtin_popen(command, mode);
            if (f)
                return f;
        }
    }
    if (map && getpid() == tt_pid)
        fast_sqlite_flush_all();
    t0 = probe_on() ? probe_mono_us() : 0;
    f = popen(command, mode);
    if (f && probe_on())
        probe_popened(f, nchildren, command, t0);
    return f;
}

static int lc_pclose(FILE *f) {
    for (int i = 0; i < FAST_STREAM_MAX; i++) {
        if (fast_streams[i].f == f) {
            int ws = fast_streams[i].wait_status;
            fclose(f);
            return ws;
        }
    }
    int rc = pclose(f), err = errno;
    if (probe_on())
        probe_pclosed(f, probe_lt());
    errno = err;
    return rc;
}

static int lc_system(const char *command) {
    int64_t t0;
    int rc, err;
    if (probe_on() && probe_is_mark(command)) { /* probe mode only: a snapshot, no child, no draw */
        probe_mark_row(command);
        return 0;
    }
    charge_child();
    if (map && getpid() == tt_pid && !probe_on() && fast_builtins_on) {
        rc = try_fast_builtin_system(command);
        if (rc >= 0)
            return rc;
    }
    if (map && getpid() == tt_pid)
        fast_sqlite_flush_all();
    t0 = probe_on() ? probe_mono_us() : 0;
    rc = system(command);
    err = errno;
    if (probe_on())
        probe_child_row("system", nchildren, command, t0, probe_lt());
    errno = err;
    return rc;
}

static FILE *lc_fopen(const char *path, const char *mode) {
    if (map && getpid() == tt_pid && fast_cov_on && !probe_on() && mode && mode[0] == 'a' && is_cov_log_path(path)) {
        if (cov_fd < 0) {
            int fd = open(path, O_WRONLY | O_APPEND | O_CREAT | O_CLOEXEC, 0644);
            if (fd < 0)
                return NULL;
            cov_fd = fd;
            snprintf(cov_path_buf, sizeof(cov_path_buf), "%s", path);
        }
        if (strcmp(cov_path_buf, path) == 0) {
            FILE *cf = funopen(&cov_fd, NULL, cov_writefn, NULL, cov_closefn);
            if (cf) {
                setvbuf(cf, NULL, _IONBF, 0);
                return cf;
            }
        }
    }
    FILE *f = fopen(path, mode);
    if (f && probe_on() && probe_is_tin(path, mode))
        probe_read_row(path, probe_lt());
    return f;
}

/* ---- pulse ---- */

/* FIN of a MUD-closed connection has reached tt++'s socket. Only asked when no
 * data is pending (FIONREAD 0): data in front of the FIN is for tt++ to read. */
static int fin_landed(int fd) {
    char c;
    ssize_t r = recv(fd, &c, 1, MSG_PEEK | MSG_DONTWAIT);
    if (r < 0 && (errno == EAGAIN || errno == EWOULDBLOCK))
        return 0;
    return 1; /* 0 = EOF; > 0 = data arrived meanwhile; other errors = gone */
}

/* The fake MUD is behind at logical instant `now` (design §3 step 1). Never waits
 * for tt++ itself: tt++ is the caller. A connection tt++ has closed still counts until
 * the MUD has seen it end (its reader read EOF) or closed it itself: the bytes tt++ wrote
 * before the close are processed at the instant they were sent. */
static int mud_behind(int64_t now) {
    if (LOAD(map->mud_due_us) <= now)
        return 1;
    for (int i = 0; i < LC_NSLOTS; i++) {
        int fd = slot_fd[i] - 1;
        lc_slot *s = &map->slot[i];
        int64_t state;
        int avail = 0;

        if (fd < 0) {
            if (LOAD(s->port) != 0 && LOAD(s->mud_open) != LC_MUD_CLOSED && !LOAD(s->mud_eof))
                return 1;
            continue;
        }
        state = LOAD(s->mud_open);
        if (state == LC_MUD_NEW)
            return 1;
        if (state == LC_MUD_OPEN) {
            if (LOAD(s->mud_in) < s->tt_out)
                return 1;
            if (LOAD(s->mud_out) == s->tt_in)
                continue;  /* socket has 0 unread MUD bytes; FIN impossible while OPEN */
        }
        if (ioctl(fd, FIONREAD, &avail) != 0)
            avail = 0;
        if (LOAD(s->mud_out) != s->tt_in + avail)
            return 1;
        if (state == LC_MUD_CLOSED && avail == 0 && !fin_landed(fd))
            return 1;
    }
    return LOAD(map->mud_due_us) <= now;
}

static void wait_for_mud(int64_t now) {
    struct timespec poll = {0, LC_POLL_NS};
    while (mud_behind(now))
        nanosleep(&poll, NULL);
}

/* tt++ passes 10 ms (100 ms hibernating) minus the pulse's work span. Under a frozen
 * clock the span is the number of utime() calls (utils.c utime() returns
 * gtd->utime++), so round up to the pulse: every pulse is exactly one pulse long. */
static int64_t pulse_length(int64_t us) {
    if (us <= LC_PULSE_US)
        return LC_PULSE_US;
    if (us <= LC_HIBERNATE_PULSE_US)
        return LC_HIBERNATE_PULSE_US;
    return us;
}

/* select(n, {0}, NULL, NULL, timeout > 0): the read set holds stdin and nothing else. */
static int stdin_only(int nfds, fd_set *r, fd_set *w, fd_set *e, struct timeval *timeout) {
    if (nfds <= 0 || !r || w || e || !timeout || (timeout->tv_sec <= 0 && timeout->tv_usec <= 0))
        return 0;
    if (!FD_ISSET(0, r))
        return 0;
    for (int fd = 1; fd < nfds && fd < FD_SETSIZE; fd++)
        if (FD_ISSET(fd, r))
            return 0;
    return 1;
}

/* The connect retry wait (session.c connect_session) on the logical clock: return at once
 * when stdin is readable, otherwise sleep the timeout one pulse at a time, waiting for the
 * MUD at every instant as the pulse sleep does. */
static int stdin_wait(fd_set *r, struct timeval *timeout) {
    int64_t left = (int64_t)timeout->tv_sec * 1000000 + timeout->tv_usec;

    for (;;) {
        fd_set probe;
        struct timeval zero = {0, 0};
        int64_t now = logical_now(), limit = LOAD(map->limit_us), next;
        int rc;

        FD_ZERO(&probe);
        FD_SET(0, &probe);
        rc = select(1, &probe, NULL, NULL, &zero);
        if (rc != 0) {
            if (rc > 0) {
                FD_ZERO(r);
                FD_SET(0, r);
            }
            return rc;
        }
        if (left <= 0) {
            FD_ZERO(r);
            return 0;
        }
        if (now >= limit) { /* clock stopped at the cap: wait for real */
            struct timeval rest = {(time_t)(left / 1000000), (suseconds_t)(left % 1000000)};
            park(LC_TT_PARKED);
            rc = select(1, r, NULL, NULL, &rest);
            park(LC_TT_RUNNING);
            return rc;
        }
        /* parked only inside the MUD waits: the stdin probe above may return at once */
        park(LC_TT_PARKED);
        wait_for_mud(now);
        next = now + (left < LC_PULSE_US ? left : LC_PULSE_US);
        if (next > limit)
            next = limit;
        left -= next - now;
        STORE(map->logical_us, next);
        wait_for_mud(next);
        park(LC_TT_RUNNING);
    }
}

static int lc_select(int nfds, fd_set *r, fd_set *w, fd_set *e, struct timeval *timeout) {
    int64_t us, now, limit, next;
    int err = errno;

    if (map && stdin_only(nfds, r, w, e, timeout)) {
        int rc;
        if (npending)
            resolve_all();
        rc = stdin_wait(r, timeout);
        if (rc >= 0)
            errno = err;
        return rc;
    }
    if (!map || nfds != 0 || r || w || e || !timeout)
        return select(nfds, r, w, e, timeout);
    us = (int64_t)timeout->tv_sec * 1000000 + timeout->tv_usec;
    now = logical_now();
    limit = LOAD(map->limit_us);
    if (us <= 0)
        return select(nfds, r, w, e, timeout);
    if (now >= limit) { /* clock stopped at the cap: idle for real (the run ends as TIMEOUT) */
        int rc;
        park(LC_TT_PARKED);
        rc = select(nfds, r, w, e, timeout);
        park(LC_TT_RUNNING);
        return rc;
    }
    if (npending)
        resolve_all();
    /* after resolve_all: every connection tt++ has is published before the MUD may react */
    park(LC_TT_PARKED);
    wait_for_mud(now);
    next = now + pulse_length(us);
    if (next > limit)
        next = limit;
    STORE(map->logical_us, next);
    STORE(map->tt_pulses, map->tt_pulses + 1);
    wait_for_mud(next);
    /* child-process debt beyond this pulse: tt++ was blocked, the MUD went on (one pulse a step) */
    debt_us -= pulse_length(us);
    while (debt_us > 0 && next < limit) {
        next += LC_PULSE_US;
        if (next > limit)
            next = limit;
        debt_us -= LC_PULSE_US;
        STORE(map->logical_us, next);
        wait_for_mud(next);
    }
    debt_us = 0;
    park(LC_TT_RUNNING);
    errno = err;
    return 0;
}

DYLD_INTERPOSE(lc_gettimeofday, gettimeofday)
DYLD_INTERPOSE(lc_time, time)
DYLD_INTERPOSE(lc_select, select)
DYLD_INTERPOSE(lc_connect, connect)
DYLD_INTERPOSE(lc_read, read)
DYLD_INTERPOSE(lc_write, write)
DYLD_INTERPOSE(lc_close, close)
DYLD_INTERPOSE(lc_popen, popen)
DYLD_INTERPOSE(lc_pclose, pclose)
DYLD_INTERPOSE(lc_system, system)
DYLD_INTERPOSE(lc_fopen, fopen)
