use axum::http;

use crate::server;
use crate::server::api::auth;
use crate::server::api::spa::static_handler;
use crate::server::api::ws::ws_logs;
use crate::server::errors::{AppError, AppResult};
use crate::server::infrastructure::service_register::ServiceRegister;
use crate::server::infrastructure::users::Backend;
use axum::http::HeaderValue;
use axum::routing::get;
use axum_login::{AuthManagerLayerBuilder, login_required};
use error_stack::ResultExt;
use std::net::SocketAddr;
use std::env;
use time::Duration;
use tokio::signal;
use tokio::task::AbortHandle;
use tower_http::cors::{AllowMethods, CorsLayer};
use tower_sessions::cookie::Key;
use tower_sessions::{ExpiredDeletion, Expiry, SessionManagerLayer};
use tower_sessions_sqlx_store::SqliteStore;
use tracing::{error, info};

/// 应用程序控制器，负责启动和管理Web服务器
pub struct ApplicationController;

impl ApplicationController {
    /// 启动Web服务器
    pub async fn serve(
        addr: &SocketAddr,
        enable_login_guard: bool,
        no_open_browser: bool,
        service_register: ServiceRegister,
    ) -> AppResult<()> {
        // 会话层配置
        // 使用 tower-sessions 建立会话层，将会话作为请求扩展提供
        let session_store = SqliteStore::new(service_register.pool.clone());
        session_store
            .migrate()
            .await
            .change_context(AppError::Unknown)?;

        // 启动定期清理过期会话的任务
        let deletion_task = tokio::task::spawn(
            session_store
                .clone()
                .continuously_delete_expired(tokio::time::Duration::from_secs(60)),
        );

        // 生成用于签名会话cookie的加密密钥
        // let key = Key::generate();

        // 配置会话管理层
        let session_layer = SessionManagerLayer::new(session_store)
            .with_secure(false)
            .with_name("biliup.sid")
            .with_expiry(Expiry::OnInactivity(Duration::days(7)));
        // .with_signed(key);

        // 认证服务配置
        // 将会话层与后端结合，建立认证服务，将认证会话作为请求扩展提供
        let backend = Backend::new(service_register.pool.clone());
        let auth_layer = AuthManagerLayerBuilder::new(backend, session_layer).build();

        // 构建应用程序路由
        // 是否启用登录保护
        let mut app = server::router::router(service_register.clone());
        if enable_login_guard {
            app = app
                .route_layer(login_required!(Backend)) // 添加登录验证中间件
                .merge(auth::router()); // 合并认证路由
        }
        app = app
            .layer(auth_layer) // 添加认证层
            .layer(
                // CORS配置 - 跨域资源共享
                // 详见 https://docs.rs/tower-http/latest/tower_http/cors/index.html
                // 注意：对于某些请求类型（如POST application/json），
                // 需要添加 ".allow_headers([http::header::CONTENT_TYPE])"
                // 参考：https://github.com/tokio-rs/axum/issues/849
                CorsLayer::new()
                    .allow_headers([http::header::CONTENT_TYPE])
                    .allow_origin("http://localhost:3000".parse::<HeaderValue>().unwrap())
                    .allow_methods(AllowMethods::any()),
            )
            .route("/v1/ws/logs", get(ws_logs)) // 获取视频列表
            .fallback(static_handler); // 静态文件处理回退

        // 启动HTTP服务器
        info!("routes initialized, listening on {}", addr);
        let listener = tokio::net::TcpListener::bind(addr)
            .await
            .change_context(AppError::Unknown)?;

        // 服务成功启动（端口已绑定）后，用系统默认浏览器打开服务界面
        // 看门狗/任务计划等无人值守自动拉起时带 --no-open-browser，不弹窗
        if !no_open_browser {
            open_service_ui(addr);
        } else {
            info!("auto-open browser disabled (--no-open-browser), skipping");
        }

        axum::serve(listener, app)
            .with_graceful_shutdown(shutdown_signal(
                deletion_task.abort_handle(),
                service_register,
            ))
            .await
            .change_context(AppError::Unknown)
            .attach("error while starting API server")?;

        // 等待会话清理任务完成
        match deletion_task.await {
            Ok(Ok(())) => { /* 正常完成 */ }
            Ok(Err(e)) => {
                // 真正业务错误
                return Err(e).change_context(AppError::Unknown);
            }
            Err(join_err) if join_err.is_cancelled() => {
                info!("Deletion task cancelled on shutdown");
            }
            Err(join_err) if join_err.is_panic() => {
                error!("Deletion task panicked: {join_err}");
                return Err(AppError::Unknown.into());
            }
            Err(join_err) => {
                error!("Join error: {join_err}");
                return Err(AppError::Unknown.into());
            }
        }

        Ok(())
    }
}

/// 服务成功启动后，用系统默认浏览器打开服务界面。
///
/// 行为复制自 agents2api：端口绑定成功即视为服务启动完成，此时打开 `http://<host>:<port>/`。
///
/// 开关（任一命中即不弹，二者取或）：
/// 1. `--no-open-browser` CLI 标志：`serve()` 的 `no_open_browser` 参数为 true；
/// 2. 环境变量 `BILIUP_NO_OPEN_BROWSER`：值为 `1`/`true`/`yes`/`on`（大小写不敏感）即视为开启。
///    供看门狗/任务计划等无人值守自动拉起时使用——看门狗脚本设置该变量后仍可保持
///    `biliup.exe` 裸启（依赖 main_loop 无子命令自动补 `server` 的机制），无需改动启动命令。
///
/// 其它细节：
/// - `0.0.0.0` 等未指定地址会转换为 `127.0.0.1`，避免浏览器访问通配地址失败；
/// - 在独立线程中执行，绝不阻塞异步运行时与启动流程；
/// - 打开失败（无桌面环境/无默认浏览器等）仅记录日志，不影响服务运行。
fn open_service_ui(addr: &SocketAddr) {
    if env_flag_enabled("BILIUP_NO_OPEN_BROWSER") {
        info!("env BILIUP_NO_OPEN_BROWSER is enabled, skipping auto-open browser");
        return;
    }
    let host = if addr.ip().is_unspecified() {
        "127.0.0.1".to_string()
    } else {
        addr.ip().to_string()
    };
    let url = format!("http://{}:{}/", host, addr.port());
    info!("opening service UI in browser: {url}");
    std::thread::spawn(move || {
        if let Err(e) = open::that(&url) {
            error!("failed to open service UI in browser at {url}: {e}");
        }
    });
}

/// 判断某个布尔型开关环境变量是否被开启。
/// 认可 `1`/`true`/`yes`/`on`（大小写不敏感），其余值或未设置返回 false。
fn env_flag_enabled(key: &str) -> bool {
    matches!(
        env::var(key).unwrap_or_default().to_ascii_lowercase().as_str(),
        "1" | "true" | "yes" | "on"
    )
}

/// 优雅关闭信号处理
async fn shutdown_signal(
    deletion_task_abort_handle: AbortHandle,
    service_register: ServiceRegister,
) {
    // 监听Ctrl+C信号
    let ctrl_c = async {
        signal::ctrl_c()
            .await
            .expect("failed to install Ctrl+C handler");
    };

    // Unix系统下监听SIGTERM信号
    #[cfg(unix)]
    let terminate = async {
        signal::unix::signal(signal::unix::SignalKind::terminate())
            .expect("failed to install signal handler")
            .recv()
            .await;
    };

    // 非Unix系统下使用pending future
    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();

    // 等待任一信号触发，然后中止清理任务
    tokio::select! {
        _ = ctrl_c => { deletion_task_abort_handle.abort() },
        _ = terminate => { deletion_task_abort_handle.abort() },
    }
    service_register.cleanup().await;
}
