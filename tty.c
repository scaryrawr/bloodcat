#define _POSIX_C_SOURCE 200809L
#include <termios.h>
#include <errno.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <sys/wait.h>
#include <unistd.h>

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
