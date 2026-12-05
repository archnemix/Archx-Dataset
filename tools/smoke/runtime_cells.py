"""Synthetic compile-and-run canaries. Never use dataset content for fleet probes."""
def runtime_cells(os, prefix):
    exe = './probe.exe' if os == 'windows' else './probe'
    def cell(tag, files, *commands, suffix=''):
        return dict(job_id=f'{prefix}_{tag}{suffix}', platform=os, runtime=tag, files=files,
                    steps=[dict(name=f'command-{n}', entry_point=c, timeout=150) for n,c in enumerate(commands)])
    cells = [cell(f'python-3.{minor}', {'v.py':f'import sys\nassert sys.version_info[:2] == (3,{minor})'}, 'python v.py') for minor in range(10,15)]
    cells += [cell('node-22', {'a.js':'if(process.versions.node.split(".")[0] !== "22")process.exit(1)'},'node a.js'),
              cell('java-21', {'A.java':'class A { public static void main(String[] a) {} }'},'javac A.java','java A'),
              cell('kotlin-2', {'a.kt':'fun main() = println(42)'},'kotlinc a.kt -include-runtime -d a.jar','java -jar a.jar'),
              cell('go-1.23', {'a.go':'package main\nfunc main() {}'},'go run a.go'),
              cell('rust-stable', {'a.rs':'fn main() {}'},f'rustc a.rs -o {exe}',exe),
              cell('ruby-3.3', {'a.rb':'abort unless RUBY_VERSION.start_with?("3.3.")'},'ruby a.rb'),
              cell('php-8.3', {'a.php':'<?php exit(PHP_VERSION_ID >= 80300 && PHP_VERSION_ID < 80400 ? 0 : 1);'},'php a.php'),
              cell('swift-6', {'a.swift':'print(42)'},f'swiftc a.swift -o {exe}',exe),
              cell('gcc-14', {'a.c':'int main(void){return __GNUC__ != 14;}'},f'gcc-14 a.c -o {exe}',exe),
              cell('gcc-14', {'a.cpp':'int main(){return __GNUC__ != 14;}'},f'g++-14 a.cpp -o {exe}',exe,suffix='_cpp'),
              cell('ffmpeg', {}, 'ffmpeg -v error -f lavfi -i color=size=16x16 -frames:v 1 frame.png')]
    web = cell('node-22', {'app.tsx': 'const React = {createElement: () => 42}; const n: number = <b/>; if (n !== 42) throw Error();',
                           'style.scss': '$c: red; body {color: $c;}',
                           'build.cjs': "require('esbuild').buildSync({entryPoints:['app.tsx'],outfile:'app.js'}); require('./app.js'); if(!require('sass').compile('style.scss').css.includes('red')) process.exit(1)"},
               'node build.cjs', suffix='_frontend')
    web['steps'][0]['dependencies'] = ['esbuild@0.25.12','sass@1.93.3']
    cells.append(web)
    for v in (6,8):
        cells.append(cell(f'dotnet-{v}', {'probe.csproj':f'<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType><TargetFramework>net{v}.0</TargetFramework></PropertyGroup></Project>', 'Program.cs':'System.Console.WriteLine(42);'},'dotnet run --project probe.csproj'))
    fmt = {'linux':'elf64','macos':'macho64','windows':'win64'}[os]
    obj = 'global ' + ('_main\n_main:' if os=='macos' else 'main\nmain:') + '\n xor eax,eax\n ret\n'
    linker = 'clang -arch x86_64' if os=='macos' else 'gcc-14'
    cells.append(cell('nasm', {'a.asm':'section .text\n'+obj},f'nasm -f {fmt} a.asm -o a.o',f'{linker} a.o -o {exe}',exe))
    return cells
