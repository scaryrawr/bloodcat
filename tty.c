#define _POSIX_C_SOURCE 200809L
#include <termios.h>
#include <errno.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <sys/wait.h>
#include <unistd.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>

/* Inspect without changing modes: Vim may already own the raw terminal. */
int lolblood_tty_needs_raw(int fd)
{
    struct termios mode;
    int result;
    do {
        result = tcgetattr(fd, &mode);
    } while (result < 0 && errno == EINTR);
    if (result < 0) {
        return -1;
    }
    return (mode.c_lflag & (ICANON | ECHO)) != 0;
}

static volatile sig_atomic_t stop_requested;
static struct sigaction original_tstp;
static bool watching_jobs;

static void request_stop(int signal_number) {
    (void)signal_number;
    stop_requested = 1;
}

int lolblood_tty_job_begin(void) {
    struct sigaction action = {0};
    action.sa_handler = request_stop;
    sigemptyset(&action.sa_mask);
    if (sigaction(SIGTSTP, &action, &original_tstp) < 0) return errno;
    stop_requested = 0;
    watching_jobs = true;
    return 0;
}

void lolblood_tty_job_finish(void) {
    if (watching_jobs) sigaction(SIGTSTP, &original_tstp, NULL);
    watching_jobs = false;
}

int lolblood_tty_job_pending(uint32_t child) {
    if (stop_requested) return 1;
    if (child <= 1) return 0;
    siginfo_t info = {0};
    if (waitid(P_PID, child, &info, WSTOPPED | WNOHANG | WNOWAIT) < 0) return 0;
    return info.si_pid != 0 && info.si_code == CLD_STOPPED;
}

/* Called only after the screen, protocols, and termios have been restored. */
int lolblood_tty_job_pause(uint32_t child, int master) {
    stop_requested = 0;
    pid_t foreground = tcgetpgrp(master);
    siginfo_t info = {0};
    if (child > 1) {
        /* Consume only stop notifications; never steal exit status from pkg/pty. */
        (void)waitid(P_PID, child, &info, WSTOPPED | WNOHANG);
        (void)kill(-(pid_t)child, SIGSTOP);
    }
    if (foreground > 1 && foreground != (pid_t)child) (void)kill(-foreground, SIGSTOP);
    if (raise(SIGSTOP) != 0) return errno;
    /* A shell's `bg` must not let us take raw input or repaint its prompt. */
    while (isatty(STDIN_FILENO) && tcgetpgrp(STDIN_FILENO) != getpgrp()) {
        if (raise(SIGSTOP) != 0) return errno;
    }
    if (child > 1) (void)kill(-(pid_t)child, SIGCONT);
    if (foreground > 1 && foreground != (pid_t)child) (void)kill(-foreground, SIGCONT);
    return 0;
}

/* A session-leader supervisor keeps the actual command's foreground process
 * group non-orphaned. In particular, Linux must not discard its SIGTSTP. */
static volatile sig_atomic_t session_child;
static volatile sig_atomic_t session_signal;
static volatile sig_atomic_t session_continued;

static void session_continue(int number) {
    (void)number;
    session_continued = 1;
}

static void session_terminate(int number) {
    session_signal = number;
    if (session_child > 1) (void)kill(-(pid_t)session_child, number);
}

static char *executable_path(const char *program, int *error) {
    *error = ENOENT;
    if (!program[0]) return NULL;
    const char *path = strchr(program, '/') ? "" : getenv("PATH");
    if (!path) path = "/usr/bin:/bin";
    bool direct = strchr(program, '/') != NULL;
    for (const char *entry = path;;) {
        const char *colon = direct ? NULL : strchr(entry, ':');
        size_t prefix = direct ? 0 : (colon ? (size_t)(colon - entry) : strlen(entry));
        size_t n = prefix + (prefix ? 1 : 0) + strlen(program) + 1;
        char *candidate = malloc(n);
        if (!candidate) { *error = ENOMEM; return NULL; }
        size_t at = 0;
        if (prefix) { memcpy(candidate, entry, prefix); at = prefix; candidate[at++] = '/'; }
        memcpy(candidate + at, program, strlen(program) + 1);
        struct stat st;
        if (stat(candidate, &st) == 0) {
            if (S_ISREG(st.st_mode) && access(candidate, X_OK) == 0) return candidate;
            *error = EACCES;
        } else if (errno != ENOENT && errno != ENOTDIR) *error = errno;
        free(candidate);
        if (direct || !colon) return NULL;
        entry = colon + 1;
    }
}

int lolblood_tty_command_check(const uint8_t *bytes, size_t n) {
    if (!n || !memchr(bytes, 0, n)) return 127;
    int error;
    char *path = executable_path((const char *)bytes, &error);
    free(path);
    return path ? 0 : (error == ENOENT || error == ENOTDIR ? 127 : 126);
}

int lolblood_tty_session(const uint8_t *bytes, size_t n) {
    if (!n || bytes[n - 1] != 0) return 126;
    size_t count = 0;
    for (size_t i = 0; i < n; i++) if (!bytes[i]) count++;
    if (!count) return 126;
    char **args = calloc(count + 1, sizeof(*args));
    char **shell_args = calloc(count + 2, sizeof(*shell_args));
    if (!args || !shell_args) { free(args); free(shell_args); return 126; }
    size_t index = 0;
    args[index++] = (char *)bytes;
    for (size_t i = 0; i + 1 < n; i++) if (!bytes[i]) args[index++] = (char *)bytes + i + 1;
    int error;
    char *path = executable_path(args[0], &error);
    if (!path) { free(args); free(shell_args); return error == ENOENT || error == ENOTDIR ? 127 : 126; }
    shell_args[0] = (char *)"sh";
    shell_args[1] = path;
    for (size_t i = 1; i < count; i++) shell_args[i + 1] = args[i];
    int gate[2];
    if (pipe(gate) < 0) { free(path); free(args); free(shell_args); return 126; }
    (void)fcntl(gate[0], F_SETFD, FD_CLOEXEC);
    (void)fcntl(gate[1], F_SETFD, FD_CLOEXEC);
    sigset_t blocked, previous;
    sigemptyset(&blocked);
    sigaddset(&blocked, SIGHUP); sigaddset(&blocked, SIGTERM); sigaddset(&blocked, SIGQUIT);
    sigprocmask(SIG_BLOCK, &blocked, &previous);
    struct sigaction action = {0};
    action.sa_handler = session_terminate;
    sigemptyset(&action.sa_mask);
    sigaction(SIGHUP, &action, NULL); sigaction(SIGTERM, &action, NULL); sigaction(SIGQUIT, &action, NULL);
    signal(SIGINT, SIG_IGN); signal(SIGTTOU, SIG_IGN); signal(SIGTTIN, SIG_IGN);
    signal(SIGCONT, session_continue);
    pid_t pid = fork();
    if (pid == 0) {
        close(gate[1]);
        (void)setpgid(0, 0);
        const int defaults[] = {SIGHUP, SIGTERM, SIGQUIT, SIGINT, SIGTSTP, SIGTTIN, SIGTTOU, SIGPIPE, SIGCONT};
        struct sigaction reset = {0}; reset.sa_handler = SIG_DFL; sigemptyset(&reset.sa_mask);
        for (size_t i = 0; i < sizeof(defaults) / sizeof(*defaults); i++) sigaction(defaults[i], &reset, NULL);
        sigprocmask(SIG_SETMASK, &previous, NULL);
        char ready;
        ssize_t got;
        do { got = read(gate[0], &ready, 1); } while (got < 0 && errno == EINTR);
        close(gate[0]);
        if (got != 1) _exit(126);
        extern char **environ;
        execve(path, args, environ);
        if (errno == ENOEXEC) execve("/bin/sh", shell_args, environ);
        _exit(errno == ENOENT ? 127 : 126);
    }
    close(gate[0]);
    if (pid < 0) { close(gate[1]); sigprocmask(SIG_SETMASK, &previous, NULL); free(path); free(args); free(shell_args); return 126; }
    session_child = pid;
    (void)setpgid(pid, pid);
    bool foreground = tcsetpgrp(STDIN_FILENO, pid) == 0;
    if (foreground) { ssize_t wrote; do { wrote = write(gate[1], "x", 1); } while (wrote < 0 && errno == EINTR); }
    close(gate[1]);
    sigprocmask(SIG_SETMASK, &previous, NULL);
    int status = 0;
    for (;;) {
        pid_t waited = waitpid(pid, &status, WUNTRACED);
        if (waited < 0 && errno == EINTR) continue;
        if (waited < 0) { status = 126 << 8; break; }
        if (WIFSTOPPED(status)) {
            if (WSTOPSIG(status) == SIGSTOP && session_continued) {
                session_continued = 0;
                continue;
            }
            session_continued = 0;
            (void)raise(SIGSTOP);
            (void)kill(-pid, SIGCONT);
            session_continued = 0;
            continue;
        }
        break;
    }
    (void)tcsetpgrp(STDIN_FILENO, getpgrp());
    free(path); free(args); free(shell_args);
    if (session_signal) return 128 + session_signal;
    return WIFEXITED(status) ? WEXITSTATUS(status) : WIFSIGNALED(status) ? 128 + WTERMSIG(status) : 126;
}
