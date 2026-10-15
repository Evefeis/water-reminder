fn main() {
    // 图标/版本信息由 tauri-build 自己的 tauri-winres 步骤嵌入
    //（Windows 资源编译器通过 RC_x86_64_pc_windows_msvc 环境变量指定）
    tauri_build::build()
}
