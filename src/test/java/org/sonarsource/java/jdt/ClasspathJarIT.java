/*
 * Eclipse JDT Core Package
 * Copyright (C) SonarSource Sàrl
 * mailto:info AT sonarsource DOT com
 *
 * You can redistribute and/or modify this program under the terms of
 * the Sonar Source-Available License Version 1, as published by SonarSource Sàrl.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
 * See the Sonar Source-Available License for more details.
 *
 * You should have received a copy of the Sonar Source-Available License
 * along with this program; if not, see https://sonarsource.com/license/ssal/
 */
package org.sonarsource.java.jdt;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Enumeration;
import java.util.jar.Attributes;
import java.util.jar.JarEntry;
import java.util.jar.JarOutputStream;
import java.util.jar.Manifest;
import java.util.stream.Stream;
import java.util.zip.ZipEntry;
import java.util.zip.ZipFile;
import org.eclipse.jdt.internal.compiler.batch.ClasspathJar;
import org.eclipse.jdt.internal.compiler.batch.ClasspathJmod;
import org.eclipse.jdt.internal.compiler.batch.ClasspathMultiReleaseJar;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.EnumSource;
import org.junit.jupiter.params.provider.MethodSource;
import org.junit.jupiter.params.provider.ValueSource;

import static org.assertj.core.api.Assertions.assertThat;

class ClasspathJarIT {

  @TempDir
  Path temp;

  @ParameterizedTest
  @ValueSource(classes = {ClasspathJar.class, ClasspathJmod.class, ClasspathMultiReleaseJar.class})
  void replacement_is_loaded_from_the_shaded_jar(Class<?> replacement) {
    assertThat(Path.of(replacement.getProtectionDomain().getCodeSource().getLocation().getPath()).getFileName().toString())
      .startsWith("jdt-package-").endsWith(".jar");
  }

  @ParameterizedTest
  @EnumSource(ArchiveType.class)
  void all_packages_are_indexed_in_one_scan(ArchiveType type) throws IOException {
    Path jar = jar(type, "library.jar", "present/Example.class", "other/Example.class");
    try (CountingClasspath classpath = new CountingClasspath(type, jar, true)) {
      for (int i = 0; i < 5; i++) {
        assertThat(classpath.hasCompilationUnit("present", null)).isTrue();
        assertThat(classpath.hasCompilationUnit("absent", null)).isFalse();
        assertThat(classpath.hasCompilationUnit("other", null)).isTrue();
      }
      assertThat(classpath.zip().enumerations).isEqualTo(1);
    }
  }

  @ParameterizedTest
  @EnumSource(ArchiveType.class)
  void module_name_does_not_affect_the_result_or_cache_key(ArchiveType type) throws IOException {
    Path jar = jar(type, "library.jar", "present/Example.class");
    try (CountingClasspath classpath = new CountingClasspath(type, jar, true)) {
      for (String module : new String[]{null, "first.module", "second.module"}) {
        assertThat(classpath.hasCompilationUnit("present", module)).isTrue();
        assertThat(classpath.hasCompilationUnit("absent", module)).isFalse();
      }
      assertThat(classpath.zip().enumerations).isEqualTo(1);
    }
  }

  @ParameterizedTest
  @EnumSource(ArchiveType.class)
  void instances_have_independent_caches(ArchiveType type) throws IOException {
    Path first = jar(type, "first.jar", "present/Example.class");
    Path second = jar(type, "second.jar", "absent/Example.class");
    try (CountingClasspath a = new CountingClasspath(type, first, true);
         CountingClasspath b = new CountingClasspath(type, first, true);
         CountingClasspath c = new CountingClasspath(type, second, true)) {
      for (int i = 0; i < 2; i++) {
        assertThat(a.hasCompilationUnit("present", null)).isTrue();
        assertThat(b.hasCompilationUnit("present", null)).isTrue();
        assertThat(c.hasCompilationUnit("present", null)).isFalse();
      }
      assertThat(a.zip().enumerations).isEqualTo(1);
      assertThat(b.zip().enumerations).isEqualTo(1);
      assertThat(c.zip().enumerations).isEqualTo(1);
    }
  }

  @ParameterizedTest
  @EnumSource(ArchiveType.class)
  void existing_package_and_entry_matching_is_preserved(ArchiveType type) throws IOException {
    Path jar = jar(type, "library.jar", "Root.class", "parent/child/Example.class", "resources/readme.txt", "empty/",
      "similarity/Example.class", "upper/Example.CLASS", "nested/pkg/Example.class", "source/Example.java");
    try (CountingClasspath classpath = new CountingClasspath(type, jar, true)) {
      String[] packages = {"", "parent", "parent/child", "resources", "empty", "similar", "similarity", "upper", "nested/pkg", "source"};
      boolean[] expected = {false, false, true, false, false, false, true, true, true, false};
      for (int repetition = 0; repetition < 2; repetition++) {
        for (int i = 0; i < packages.length; i++) {
          assertThat(classpath.hasCompilationUnit(packages[i], null)).as("package %s", packages[i]).isEqualTo(expected[i]);
        }
      }
      assertThat(classpath.zip().enumerations).isEqualTo(1);
    }
  }

  @ParameterizedTest
  @MethodSource("archiveTypesAndOwnership")
  void reset_invalidates_both_results_even_when_the_zip_is_borrowed(ArchiveType type, boolean closeZipFileAtEnd) throws IOException {
    Path jar = jar(type, "library.jar", "present/Example.class");
    try (CountingClasspath classpath = new CountingClasspath(type, jar, closeZipFileAtEnd)) {
      assertThat(classpath.hasCompilationUnit("present", null)).isTrue();
      assertThat(classpath.hasCompilationUnit("absent", null)).isFalse();
      CountingZipFile original = classpath.zip();
      assertThat(original.enumerations).isEqualTo(1);

      classpath.reset();
      assertThat(original.closed).isEqualTo(closeZipFileAtEnd);
      classpath.initialize();
      CountingZipFile current = classpath.zip();
      int before = current.enumerations;
      for (int i = 0; i < 2; i++) {
        assertThat(classpath.hasCompilationUnit("present", null)).isTrue();
        assertThat(classpath.hasCompilationUnit("absent", null)).isFalse();
      }
      assertThat(current.enumerations - before).isEqualTo(1);
      assertThat(current == original).isEqualTo(!closeZipFileAtEnd);
    }
  }

  @Test
  void jmod_only_indexes_entries_below_the_classes_folder() throws IOException {
    Path jar = jar("library.jmod", "classes/present/Example.class", "outside/Example.class", "bin/tool.class", "classesOther/Example.class");
    try (CountingClasspath classpath = new CountingClasspath(ArchiveType.JMOD, jar, true)) {
      for (int i = 0; i < 2; i++) {
        assertThat(classpath.hasCompilationUnit("present", null)).isTrue();
        for (String ignored : new String[]{"classes/present", "outside", "bin", "classesOther"}) {
          assertThat(classpath.hasCompilationUnit(ignored, null)).as("package %s", ignored).isFalse();
        }
      }
      assertThat(classpath.zip().enumerations).isEqualTo(1);
    }
  }

  @ParameterizedTest
  @ValueSource(booleans = {true, false})
  void multi_release_entries_respect_the_manifest_and_target_release(boolean multiRelease) throws IOException {
    Path jar = jar("multi-release.jar", multiRelease, "root/Example.class",
      "META-INF/versions/9/older/Example.class", "META-INF/versions/17/versioned/Example.class",
      "META-INF/versions/21/future/Example.class", "META-INF/versions/8/unsupported/Example.class",
      "META-INF/versions/017/leadingZero/Example.class", "META-INF/versions/invalid/malformed/Example.class");
    try (CountingClasspath classpath = new CountingClasspath(ArchiveType.MULTI_RELEASE, jar, true)) {
      for (int i = 0; i < 2; i++) {
        assertThat(classpath.hasCompilationUnit("root", null)).isTrue();
        assertThat(classpath.hasCompilationUnit("older", null)).isEqualTo(multiRelease);
        assertThat(classpath.hasCompilationUnit("versioned", null)).isEqualTo(multiRelease);
        for (String ignored : new String[]{"future", "unsupported", "leadingZero", "malformed"}) {
          assertThat(classpath.hasCompilationUnit(ignored, null)).as("package %s", ignored).isFalse();
        }
        assertThat(classpath.hasCompilationUnit("META-INF/versions/17/versioned", null)).isEqualTo(!multiRelease);
        assertThat(classpath.hasCompilationUnit("META-INF/versions/21/future", null)).isEqualTo(!multiRelease);
      }
      assertThat(classpath.zip().enumerations).isEqualTo(1);
    }
  }

  private static Stream<Arguments> archiveTypesAndOwnership() {
    return Stream.of(ArchiveType.values()).flatMap(type -> Stream.of(Arguments.of(type, true), Arguments.of(type, false)));
  }

  private Path jar(ArchiveType type, String name, String... entries) throws IOException {
    String[] archiveEntries = Stream.of(entries).map(entry -> type == ArchiveType.JMOD ? "classes/" + entry : entry).toArray(String[]::new);
    return jar(name, type == ArchiveType.MULTI_RELEASE, archiveEntries);
  }

  private Path jar(String name, String... entries) throws IOException {
    return jar(name, false, entries);
  }

  private Path jar(String name, boolean multiRelease, String... entries) throws IOException {
    Path path = temp.resolve(name);
    Manifest manifest = new Manifest();
    manifest.getMainAttributes().put(Attributes.Name.MANIFEST_VERSION, "1.0");
    manifest.getMainAttributes().put(Attributes.Name.MULTI_RELEASE, Boolean.toString(multiRelease));
    try (JarOutputStream output = new JarOutputStream(Files.newOutputStream(path), manifest)) {
      for (String entry : entries) {
        output.putNextEntry(new JarEntry(entry));
        output.closeEntry();
      }
    }
    return path;
  }

  private enum ArchiveType {
    JAR, JMOD, MULTI_RELEASE
  }

  private static class CountingClasspath implements AutoCloseable {
    private final ClasspathJar delegate;
    private CountingZipFile zip;

    CountingClasspath(ArchiveType type, Path jar, boolean closeZipFileAtEnd) throws IOException {
      this.delegate = switch (type) {
        case JAR -> new ClasspathJar(jar.toFile(), closeZipFileAtEnd, null, null) {
          @Override
          public void initialize() throws IOException {
            if (this.zipFile == null) {
              this.zipFile = openZip(jar);
            }
          }
        };
        case JMOD -> new ClasspathJmod(jar.toFile(), closeZipFileAtEnd, null, null) {
          @Override
          public void initialize() throws IOException {
            if (this.zipFile == null) {
              this.zipFile = openZip(jar);
            }
          }
        };
        case MULTI_RELEASE -> new ClasspathMultiReleaseJar(jar.toFile(), closeZipFileAtEnd, null, null, "17") {
          @Override
          public void initialize() throws IOException {
            if (this.zipFile == null) {
              this.zipFile = openZip(jar);
            }
          }
        };
      };
      initialize();
    }

    private CountingZipFile openZip(Path jar) throws IOException {
      this.zip = new CountingZipFile(jar);
      return this.zip;
    }

    void initialize() throws IOException {
      delegate.initialize();
    }

    boolean hasCompilationUnit(String qualifiedPackageName, String moduleName) {
      return delegate.hasCompilationUnit(qualifiedPackageName, moduleName);
    }

    void reset() {
      delegate.reset();
    }

    CountingZipFile zip() {
      return this.zip;
    }

    @Override
    public void close() throws IOException {
      zip.close();
    }
  }

  private static class CountingZipFile extends ZipFile {
    int enumerations;
    boolean closed;

    CountingZipFile(Path jar) throws IOException {
      super(jar.toFile());
    }

    @Override
    public Enumeration<? extends ZipEntry> entries() {
      enumerations++;
      return super.entries();
    }

    @Override
    public void close() throws IOException {
      closed = true;
      super.close();
    }
  }
}
