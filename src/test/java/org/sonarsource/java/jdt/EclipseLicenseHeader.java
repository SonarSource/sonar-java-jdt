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
import java.util.regex.Pattern;

/**
 * Rules for the license header of the files in {@code src/main/java}. Every file must carry the Eclipse Public License 2.0
 * notice, and the copyright depends on the origin of the file:
 * <ul>
 *   <li>a file overriding an ECJ class is a derivative work and keeps the original (IBM) copyright;</li>
 *   <li>a file written by us carries the Sonar copyright.</li>
 * </ul>
 */
final class EclipseLicenseHeader {

  /** Header of a file overriding an ECJ class. Only the start is enforced: the years and the contributors vary per file. */
  static final String ECLIPSE_HEADER = """
    /*******************************************************************************
     * Copyright (c) 2000, 2016 IBM Corporation and others.
     *
     * This program and the accompanying materials
     * are made available under the terms of the Eclipse Public License 2.0
     * which accompanies this distribution, and is available at
     * https://www.eclipse.org/legal/epl-2.0/
     *
     * SPDX-License-Identifier: EPL-2.0
     *******************************************************************************/
    """;

  /** Header of a file written by us. The whole comment is enforced. */
  static final String SONAR_HEADER = """
    /*
     * Eclipse JDT Core Package
     * Copyright (C) SonarSource Sàrl
     * mailto:info AT sonarsource DOT com
     *
     * This program and the accompanying materials
     * are made available under the terms of the Eclipse Public License 2.0
     * which accompanies this distribution, and is available at
     * https://www.eclipse.org/legal/epl-2.0/
     *
     * SPDX-License-Identifier: EPL-2.0
     */
    """;

  private static final Pattern YEARS = Pattern.compile("Copyright \\(c\\) \\d{4}(, \\d{4})? IBM");
  private static final String YEARS_PLACEHOLDER = "Copyright (c) <years> IBM";

  private EclipseLicenseHeader() {
  }

  static List<String> violations(Path file, boolean overridesEcj) throws IOException {
    String header = leadingComment(Files.readString(file, StandardCharsets.UTF_8));
    List<String> violations = new ArrayList<>();
    if (overridesEcj) {
      // the closing line is dropped: the original header goes on with the contributors
      String expected = ECLIPSE_HEADER.substring(0, ECLIPSE_HEADER.stripTrailing().lastIndexOf('\n') + 1);
      if (!normalizeYears(header).startsWith(normalizeYears(expected))) {
        violations.add(file + " overrides an ECJ class, its license header must start with:\n" + expected);
      }
    } else if (!header.equals(SONAR_HEADER.stripTrailing())) {
      violations.add(file + " does not override an ECJ class, its license header must be:\n" + SONAR_HEADER);
    }
    return violations;
  }

  private static String normalizeYears(String text) {
    return YEARS.matcher(text).replaceFirst(YEARS_PLACEHOLDER);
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
