#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifndef _WIN32
#include <unistd.h>
#endif

#ifndef _WIN32
#include <sys/ioctl.h>
#include <sys/wait.h>

#if defined(__OpenBSD__) || defined(__APPLE__)
#include <util.h>
#elif defined(__FreeBSD__)
#include <libutil.h>
#else
#include <pty.h>
#endif

#if defined(__APPLE__)
#include <crt_externs.h>
#define environ (*_NSGetEnviron())
#else
extern char **environ;
#endif
#endif

#include "pty.h"
#include "utils.h"

#ifdef _WIN32
HRESULT(WINAPI *pCreatePseudoConsole)(COORD, HANDLE, HANDLE, DWORD, HPCON *);
HRESULT(WINAPI *pResizePseudoConsole)(HPCON, COORD);
void(WINAPI *pClosePseudoConsole)(HPCON);
#endif

static void alloc_cb(uv_handle_t *unused, size_t suggested_size, uv_buf_t *buf) {
  (void)unused;
  buf->base = xmalloc(suggested_size);
  buf->len = suggested_size;
}

static void close_cb(uv_handle_t *handle) { free(handle); }

static void async_free_cb(uv_handle_t *handle) { free((uv_async_t *)handle->data); }

pty_buf_t *pty_buf_init(char *base, size_t len) {
  pty_buf_t *buf = xmalloc(sizeof(pty_buf_t));
  buf->base = xmalloc(len);
  memcpy(buf->base, base, len);
  buf->len = len;
  return buf;
}

void pty_buf_free(pty_buf_t *buf) {
  if (buf == NULL) return;
  if (buf->base != NULL) free(buf->base);
  free(buf);
}

#ifndef _WIN32
static void pty_reconnect_out(pty_process *process);
#endif

static void read_cb(uv_stream_t *stream, ssize_t n, const uv_buf_t *buf) {
  uv_read_stop(stream);
  pty_process *process = (pty_process *)stream->data;
  process->paused = true;
  if (n <= 0) {
    if (n == UV_ENOBUFS || n == 0) {
      // n == 0 is libuv's EAGAIN: the fd polled readable but read() had nothing
      // (a spurious wakeup on the pty master). Reading was stopped above, so we
      // MUST restart it here — returning would leave this pty unread for the
      // life of the connection while the websocket stays open on pings, i.e.
      // a permanently blank terminal that only a ttyd restart clears.
      pty_resume(process);
      goto done;
    }
#ifndef _WIN32
    // The PTY master can briefly return EIO when the slave side is revoked
    // and reopened (e.g. login(1) calls vhangup() before re-attaching the
    // controlling terminal). libuv reacts to any read error by clearing
    // UV_HANDLE_READABLE/WRITABLE on the stream and stopping its io_watcher,
    // so the uv_pipe_t becomes permanently unusable even though the underlying
    // kernel master fd recovers. Schedule a dup+reopen of process->out while
    // the child is still running; if the child is exiting, async_cb/process_free
    // will cancel the timer before it fires.
    if (n == UV_EIO && process_running(process)) {
      pty_reconnect_out(process);
      goto done;
    }
    process->reconnect_attempts = 0;
#endif
    process->read_cb(process, NULL, true);
    goto done;
  }
#ifndef _WIN32
  process->reconnect_attempts = 0;
#endif
  process->read_cb(process, pty_buf_init(buf->base, (size_t)n), false);

done:
  free(buf->base);
}

static void write_cb(uv_write_t *req, int unused) {
  (void)unused;
  pty_buf_t *buf = (pty_buf_t *)req->data;
  pty_buf_free(buf);
  free(req);
}

pty_process *process_init(void *ctx, uv_loop_t *loop, char *argv[], char *envp[]) {
  pty_process *process = xmalloc(sizeof(pty_process));
  memset(process, 0, sizeof(pty_process));
  process->ctx = ctx;
  process->loop = loop;
  process->argv = argv;
  process->envp = envp;
  process->columns = 80;
  process->rows = 24;
  process->exit_code = -1;
  return process;
}

bool process_running(pty_process *process) {
  return process != NULL && process->pid > 0 && uv_kill(process->pid, 0) == 0;
}

void process_free(pty_process *process) {
  if (process == NULL) return;
#ifdef _WIN32
  if (process->si.lpAttributeList != NULL) {
    DeleteProcThreadAttributeList(process->si.lpAttributeList);
    free(process->si.lpAttributeList);
  }
  if (process->pty != NULL) pClosePseudoConsole(process->pty);
  if (process->handle != NULL) CloseHandle(process->handle);
#else
  if (process->reconnect_timer != NULL) {
    process->reconnect_timer->data = NULL;
    uv_timer_stop(process->reconnect_timer);
    uv_close((uv_handle_t *)process->reconnect_timer, close_cb);
    process->reconnect_timer = NULL;
  }
  process->reconnecting = false;
  close(process->pty);
  uv_thread_join(&process->tid);
#endif
  if (process->in != NULL) uv_close((uv_handle_t *)process->in, close_cb);
  if (process->out != NULL) uv_close((uv_handle_t *)process->out, close_cb);
  if (process->argv != NULL) free(process->argv);
  if (process->cwd != NULL) free(process->cwd);
  char **p = process->envp;
  for (; *p; p++) free(*p);
  free(process->envp);
}

void pty_pause(pty_process *process) {
  if (process == NULL || process->out == NULL) return;
  if (process->paused) return;
  process->paused = true;
  uv_read_stop((uv_stream_t *)process->out);
}

void pty_resume(pty_process *process) {
  if (process == NULL || process->out == NULL) return;
#ifndef _WIN32
  if (process->reconnecting) return;
#endif
  if (!process->paused) return;
  process->out->data = process;
  int err = uv_read_start((uv_stream_t *)process->out, alloc_cb, read_cb);
  if (err != 0) {
    process->paused = true;
#ifndef _WIN32
    if ((err == UV_EIO || err == UV_EBADF || err == UV_EINVAL || err == UV_ENOTCONN) && process_running(process)) {
      pty_reconnect_out(process);
    }
#endif
    return;
  }
  process->paused = false;
}

int pty_write(pty_process *process, pty_buf_t *buf) {
  if (process == NULL) {
    pty_buf_free(buf);
    return UV_ESRCH;
  }
  uv_buf_t b = uv_buf_init(buf->base, buf->len);
  uv_write_t *req = xmalloc(sizeof(uv_write_t));
  req->data = buf;
  return uv_write(req, (uv_stream_t *)process->in, &b, 1, write_cb);
}

bool pty_resize(pty_process *process) {
  if (process == NULL) return false;
  if (process->columns <= 0 || process->rows <= 0) return false;
#ifdef _WIN32
  COORD size = {(int16_t)process->columns, (int16_t)process->rows};
  return pResizePseudoConsole(process->pty, size) == S_OK;
#else
  struct winsize size = {process->rows, process->columns, process->xpixel, process->ypixel};
  return ioctl(process->pty, TIOCSWINSZ, &size) == 0;
#endif
}

bool pty_kill(pty_process *process, int sig) {
  if (process == NULL) return false;
#ifdef _WIN32
  return TerminateProcess(process->handle, 1) != 0;
#else
  return uv_kill(-process->pid, sig) == 0;
#endif
}

#ifdef _WIN32
bool conpty_init() {
  uv_lib_t kernel;
  if (uv_dlopen("kernel32.dll", &kernel)) {
    uv_dlclose(&kernel);
    return false;
  }
  static struct {
    char *name;
    FARPROC *ptr;
  } conpty_entry[] = {{"CreatePseudoConsole", (FARPROC *)&pCreatePseudoConsole},
                      {"ResizePseudoConsole", (FARPROC *)&pResizePseudoConsole},
                      {"ClosePseudoConsole", (FARPROC *)&pClosePseudoConsole},
                      {NULL, NULL}};
  for (int i = 0; conpty_entry[i].name != NULL && conpty_entry[i].ptr != NULL; i++) {
    if (uv_dlsym(&kernel, conpty_entry[i].name, (void **)conpty_entry[i].ptr)) {
      uv_dlclose(&kernel);
      return false;
    }
  }
  return true;
}

static WCHAR *to_utf16(char *str) {
  int len = MultiByteToWideChar(CP_UTF8, 0, str, -1, NULL, 0);
  if (len <= 0) return NULL;
  WCHAR *wstr = xmalloc((len + 1) * sizeof(WCHAR));
  if (len != MultiByteToWideChar(CP_UTF8, 0, str, -1, wstr, len)) {
    free(wstr);
    return NULL;
  }
  wstr[len] = L'\0';
  return wstr;
}

// convert argv to cmdline for CreateProcessW
static WCHAR *join_args(char **argv) {
  int count = 0;
  for (char **p = argv; *p; p++) count++;

  char **quoted = xmalloc(sizeof(char *) * (count + 1));
  size_t len = 1;  // NUL
  for (int i = 0; i < count; i++) {
    quoted[i] = (char *)quote_arg(argv[i]);
    len += strlen(quoted[i]) + 1;  // separator
  }
  quoted[count] = NULL;

  // The Windows command line includes server argv plus any --url-arg values,
  // so a fixed 256-byte buffer can overflow.
  char *args = xmalloc(len);
  args[0] = '\0';
  for (int i = 0; i < count; i++) {
    if (i) strcat(args, " ");
    strcat(args, quoted[i]);
    if (quoted[i] != argv[i]) free(quoted[i]);
  }
  free(quoted);

  WCHAR *w = to_utf16(args);
  free(args);
  return w;
}

static bool conpty_setup(HPCON *hnd, COORD size, STARTUPINFOEXW *si_ex, char **in_name, char **out_name) {
  static int count = 0;
  char buf[256];
  HPCON pty = INVALID_HANDLE_VALUE;
  SECURITY_ATTRIBUTES sa = {0};
  HANDLE in_pipe = INVALID_HANDLE_VALUE;
  HANDLE out_pipe = INVALID_HANDLE_VALUE;
  const DWORD open_mode = PIPE_ACCESS_INBOUND | PIPE_ACCESS_OUTBOUND | FILE_FLAG_FIRST_PIPE_INSTANCE;
  const DWORD pipe_mode = PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT;
  DWORD pid = GetCurrentProcessId();
  bool ret = false;

  sa.nLength = sizeof(sa);

  snprintf(buf, sizeof(buf), "\\\\.\\pipe\\ttyd-term-in-%d-%d", pid, count);
  *in_name = strdup(buf);
  snprintf(buf, sizeof(buf), "\\\\.\\pipe\\ttyd-term-out-%d-%d", pid, count);
  *out_name = strdup(buf);
  in_pipe = CreateNamedPipeA(*in_name, open_mode, pipe_mode, 1, 0, 0, 30000, &sa);
  out_pipe = CreateNamedPipeA(*out_name, open_mode, pipe_mode, 1, 0, 0, 30000, &sa);
  if (in_pipe == INVALID_HANDLE_VALUE || out_pipe == INVALID_HANDLE_VALUE) {
    print_error("CreateNamedPipeA");
    goto failed;
  }

  HRESULT hr = pCreatePseudoConsole(size, in_pipe, out_pipe, 0, &pty);
  if (FAILED(hr)) {
    print_error("CreatePseudoConsole");
    goto failed;
  }

  si_ex->StartupInfo.cb = sizeof(STARTUPINFOEXW);
  si_ex->StartupInfo.dwFlags |= STARTF_USESTDHANDLES;
  si_ex->StartupInfo.hStdError = NULL;
  si_ex->StartupInfo.hStdInput = NULL;
  si_ex->StartupInfo.hStdOutput = NULL;
  size_t bytes_required;
  InitializeProcThreadAttributeList(NULL, 1, 0, &bytes_required);
  si_ex->lpAttributeList = (PPROC_THREAD_ATTRIBUTE_LIST)xmalloc(bytes_required);
  if (!InitializeProcThreadAttributeList(si_ex->lpAttributeList, 1, 0, &bytes_required)) {
    print_error("InitializeProcThreadAttributeList");
    goto failed;
  }
  if (!UpdateProcThreadAttribute(si_ex->lpAttributeList, 0, PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE, pty, sizeof(HPCON),
                                 NULL, NULL)) {
    print_error("UpdateProcThreadAttribute");
    goto failed;
  }
  count++;
  *hnd = pty;
  ret = true;
  goto done;

failed:
  ret = false;
  free(*in_name);
  *in_name = NULL;
  free(*out_name);
  *out_name = NULL;
done:
  if (in_pipe != INVALID_HANDLE_VALUE) CloseHandle(in_pipe);
  if (out_pipe != INVALID_HANDLE_VALUE) CloseHandle(out_pipe);
  return ret;
}

static void connect_cb(uv_connect_t *req, int status) {
  if (status != 0) {
    fprintf(stderr, "connect_cb: pipe connect failed: %s\n", uv_strerror(status));
  }
  free(req);
}

static void CALLBACK conpty_exit(void *context, BOOLEAN unused) {
  pty_process *process = (pty_process *)context;
  uv_async_send(&process->async);
}

static void async_cb(uv_async_t *async) {
  pty_process *process = (pty_process *)async->data;
  UnregisterWait(process->wait);

  DWORD exit_code;
  GetExitCodeProcess(process->handle, &exit_code);
  process->exit_code = (int)exit_code;
  process->exit_signal = 1;
  process->exit_cb(process);

  uv_close((uv_handle_t *)async, async_free_cb);
  process_free(process);
}

int pty_spawn(pty_process *process, pty_read_cb read_cb, pty_exit_cb exit_cb) {
  char *in_name = NULL;
  char *out_name = NULL;
  DWORD flags = EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT;
  COORD size = {(int16_t)process->columns, (int16_t)process->rows};

  if (!conpty_setup(&process->pty, size, &process->si, &in_name, &out_name)) return 1;

  SetConsoleCtrlHandler(NULL, FALSE);

  int status = 1;
  process->in = xmalloc(sizeof(uv_pipe_t));
  process->out = xmalloc(sizeof(uv_pipe_t));
  uv_pipe_init(process->loop, process->in, 0);
  uv_pipe_init(process->loop, process->out, 0);

  uv_connect_t *in_req = xmalloc(sizeof(uv_connect_t));
  uv_connect_t *out_req = xmalloc(sizeof(uv_connect_t));
  uv_pipe_connect(in_req, process->in, in_name, connect_cb);
  uv_pipe_connect(out_req, process->out, out_name, connect_cb);

  PROCESS_INFORMATION pi = {0};
  WCHAR *cmdline = NULL, *cwd = NULL;
  cmdline = join_args(process->argv);
  if (cmdline == NULL) goto cleanup;
  if (process->envp != NULL) {
    char **p = process->envp;
    for (; *p; p++) {
      WCHAR *env = to_utf16(*p);
      if (env == NULL) goto cleanup;
      _wputenv(env);
      free(env);
    }
  }
  if (process->cwd != NULL) {
    cwd = to_utf16(process->cwd);
    if (cwd == NULL) goto cleanup;
  }

  if (!CreateProcessW(NULL, cmdline, NULL, NULL, FALSE, flags, NULL, cwd, &process->si.StartupInfo, &pi)) {
    print_error("CreateProcessW");
    DWORD exitCode = 0;
    if (GetExitCodeProcess(pi.hProcess, &exitCode)) printf("== exit code: %d\n", exitCode);
    goto cleanup;
  }

  process->pid = pi.dwProcessId;
  process->handle = pi.hProcess;
  process->paused = true;
  process->read_cb = read_cb;
  process->exit_cb = exit_cb;
  process->async.data = process;
  uv_async_init(process->loop, &process->async, async_cb);

  if (!RegisterWaitForSingleObject(&process->wait, pi.hProcess, conpty_exit, process, INFINITE, WT_EXECUTEONLYONCE)) {
    print_error("RegisterWaitForSingleObject");
    goto cleanup;
  }

  status = 0;

cleanup:
  if (in_name != NULL) free(in_name);
  if (out_name != NULL) free(out_name);
  if (cmdline != NULL) free(cmdline);
  if (cwd != NULL) free(cwd);
  return status;
}
#else
static bool fd_set_cloexec(const int fd) {
  int flags = fcntl(fd, F_GETFD);
  if (flags < 0) return false;
  return (flags & FD_CLOEXEC) == 0 || fcntl(fd, F_SETFD, flags | FD_CLOEXEC) != -1;
}

static bool fd_duplicate(int fd, uv_pipe_t *pipe) {
  int fd_dup = dup(fd);
  if (fd_dup < 0) return false;

  if (!fd_set_cloexec(fd_dup)) return false;

  int status = uv_pipe_open(pipe, fd_dup);
  if (status) close(fd_dup);
  return status == 0;
}

static void wait_cb(void *arg) {
  pty_process *process = (pty_process *)arg;

  pid_t pid;
  int stat;
  do pid = waitpid(process->pid, &stat, 0);
  while (pid != process->pid && errno == EINTR);

  if (WIFEXITED(stat)) {
    process->exit_code = WEXITSTATUS(stat);
  }
  if (WIFSIGNALED(stat)) {
    int sig = WTERMSIG(stat);
    process->exit_code = 128 + sig;
    process->exit_signal = sig;
  }

  uv_async_send(&process->async);
}

static void async_cb(uv_async_t *async) {
  pty_process *process = (pty_process *)async->data;
  process->exit_cb(process);

  uv_close((uv_handle_t *)async, async_free_cb);
  process_free(process);
}

int pty_spawn(pty_process *process, pty_read_cb read_cb, pty_exit_cb exit_cb) {
  int status = 0;

  uv_disable_stdio_inheritance();

  int master, pid;
  struct winsize size = {process->rows, process->columns, process->xpixel, process->ypixel};
  pid = forkpty(&master, NULL, NULL, &size);
  if (pid < 0) {
    status = -errno;
    return status;
  } else if (pid == 0) {
    setsid();
    if (process->cwd != NULL && chdir(process->cwd) != 0) {
      perror("chdir failed");
      _exit(127);
    }
    if (process->envp != NULL) {
      char **p = process->envp;
      for (; *p; p++) putenv(*p);
    }
    int ret = execvp(process->argv[0], process->argv);
    if (ret < 0) {
      perror("execvp failed\n");
      _exit(-errno);
    }
  }

  int flags = fcntl(master, F_GETFL);
  if (flags == -1) {
    status = -errno;
    goto error;
  }
  if (fcntl(master, F_SETFL, flags | O_NONBLOCK) == -1) {
    status = -errno;
    goto error;
  }
  if (!fd_set_cloexec(master)) {
    status = -errno;
    goto error;
  }

  process->in = xmalloc(sizeof(uv_pipe_t));
  process->out = xmalloc(sizeof(uv_pipe_t));
  uv_pipe_init(process->loop, process->in, 0);
  uv_pipe_init(process->loop, process->out, 0);

  if (!fd_duplicate(master, process->in) || !fd_duplicate(master, process->out)) {
    status = -errno;
    goto error;
  }

  process->pty = master;
  process->pid = pid;
  process->paused = true;
  process->reconnect_attempts = 0;
  process->reconnecting = false;
  process->read_cb = read_cb;
  process->exit_cb = exit_cb;
  process->async.data = process;
  uv_async_init(process->loop, &process->async, async_cb);
  process->reconnect_timer = xmalloc(sizeof(uv_timer_t));
  uv_timer_init(process->loop, process->reconnect_timer);
  process->reconnect_timer->data = process;
  uv_thread_create(&process->tid, wait_cb, process);

  return 0;

error:
  close(master);
  uv_kill(pid, SIGKILL);
  waitpid(pid, NULL, 0);
  return status;
}

// Bounded exponential backoff for re-arming process->out after transient EIO
// on the PTY master (e.g. login(1) vhangup() before reopening the slave tty).
// 12 attempts starting at 20ms and capped at 200ms (~1.8s total) accommodates
// slower embedded/ARM boards while still terminating cleanly if the child dies.
#define PTY_RECONNECT_MAX_ATTEMPTS 12
#define PTY_RECONNECT_BASE_DELAY_MS 20
#define PTY_RECONNECT_MAX_DELAY_MS 200

static void reconnect_timer_cb(uv_timer_t *timer) {
  pty_process *process = (pty_process *)timer->data;
  if (process == NULL) return;

  // Tear down the poisoned pipe (the dup'd fd is closed asynchronously by libuv).
  if (process->out != NULL) {
    uv_read_stop((uv_stream_t *)process->out);
    uv_close((uv_handle_t *)process->out, close_cb);
    process->out = NULL;
  }

  // Child exited while we were backing off; async_cb handles exit delivery.
  if (!process_running(process)) {
    process->reconnecting = false;
    return;
  }

  // The kernel master fd (process->pty) remains valid; dup() + uv_pipe_open()
  // creates a fresh readable handle.
  process->out = xmalloc(sizeof(uv_pipe_t));
  uv_pipe_init(process->loop, process->out, 0);

  if (!fd_duplicate(process->pty, process->out)) {
    fprintf(stderr, "pty reconnect: fd_duplicate failed for pid %d\n", process->pid);
    uv_close((uv_handle_t *)process->out, close_cb);
    process->out = NULL;
    process->reconnecting = false;
    process->read_cb(process, NULL, true);
    return;
  }

  process->reconnecting = false;
  process->paused = true;
  pty_resume(process);
}

static void pty_reconnect_out(pty_process *process) {
  if (process == NULL || process->reconnect_timer == NULL) {
    if (process != NULL) process->read_cb(process, NULL, true);
    return;
  }
  if (process->reconnecting) return;

  if (process->reconnect_attempts >= PTY_RECONNECT_MAX_ATTEMPTS) {
    process->reconnect_attempts = 0;
    process->reconnecting = false;
    process->read_cb(process, NULL, true);
    return;
  }

  uint64_t delay = (uint64_t)PTY_RECONNECT_BASE_DELAY_MS
                   << (process->reconnect_attempts < 4 ? process->reconnect_attempts : 4);
  if (delay > PTY_RECONNECT_MAX_DELAY_MS) delay = PTY_RECONNECT_MAX_DELAY_MS;
  process->reconnect_attempts++;
  process->reconnecting = true;
  if (uv_timer_start(process->reconnect_timer, reconnect_timer_cb, delay, 0) != 0) {
    process->reconnecting = false;
    process->read_cb(process, NULL, true);
  }
}
#endif
