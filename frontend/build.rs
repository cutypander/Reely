use std::path::PathBuf;

fn main() {
    slint_build::compile("ui/main.slint").unwrap();

    let manifest_dir = PathBuf::from(std::env::var("CARGO_MANIFEST_DIR").unwrap());
    let out_dir = PathBuf::from(std::env::var("OUT_DIR").unwrap());
    let splash_deps = slint_build::compile_with_output_path(
        manifest_dir.join("ui/splash.slint"),
        out_dir.join("splash.rs"),
        slint_build::CompilerConfiguration::new(),
    )
    .unwrap();
    for dep in splash_deps {
        println!("cargo:rerun-if-changed={}", dep.display());
    }
}
