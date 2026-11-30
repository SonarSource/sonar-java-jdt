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
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;

/**
 * Rules for the license header of the files in {@code src/main/java}. Every file must carry the Eclipse Public License 2.0
 * notice, and the copyright depends on the origin of the file:
 * <ul>
 *   <li>a file overriding an ECJ class is a derivative work and keeps the original (IBM) copyright;</li>
 *   <li>a file written by us carries the Sonar copyright.</li>
 * </ul>
 */
final class EclipseLicenseHeader {

  private static final String EPL_NOTICE = "Eclipse Public License";
  private static final String EPL_SPDX = "SPDX-License-Identifier: EPL-2.0";
  private static final String COPYRIGHT = "Copyright (c)";
  private static final String SONAR_COPYRIGHT = "Copyright (C) SonarSource";

  private EclipseLicenseHeader() {
  }

  static List<String> violations(Path file, boolean overridesEcj) throws IOException {
    String header = leadingComment(Files.readString(file, StandardCharsets.UTF_8));
    List<String> violations = new ArrayList<>();
    String origin = overridesEcj ? "overrides an ECJ class" : "does not override an ECJ class";
    requireInHeader(file, origin, header, overridesEcj ? COPYRIGHT : SONAR_COPYRIGHT, violations);
    requireInHeader(file, origin, header, EPL_NOTICE, violations);
    requireInHeader(file, origin, header, EPL_SPDX, violations);
    return violations;
  }

  private static void requireInHeader(Path file, String origin, String header, String expected, List<String> violations) {
    if (!header.contains(expected)) {
      violations.add(file + " " + origin + ", its license header must contain '" + expected + "'");
    }
  }

  /** The block comment at the very top of the file, or an empty string when there is none. */
  static String leadingComment(String source) {
    String trimmed = source.stripLeading();
    if (!trimmed.startsWith("/*")) {
      return "";
    }
    int end = trimmed.indexOf("*/");
    return end < 0 ? "" : trimmed.substring(0, end + 2);
  }
}
