using System;
using System.Text.RegularExpressions;
using Microsoft.UI.Text;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Documents;
using Microsoft.UI.Xaml.Media;
using Windows.UI.Text;

namespace MetroMesh;

public static class MarkdownTextHelper
{
    private static readonly Regex InlinePattern = new(
        @"(\*\*[^*]+\*\*|\*[^*]+\*|`[^`]+`)",
        RegexOptions.Compiled);

    public static readonly DependencyProperty MarkdownProperty =
        DependencyProperty.RegisterAttached(
            "Markdown",
            typeof(string),
            typeof(MarkdownTextHelper),
            new PropertyMetadata(string.Empty, OnMarkdownChanged));

    public static string GetMarkdown(DependencyObject obj) =>
        (string)obj.GetValue(MarkdownProperty);

    public static void SetMarkdown(DependencyObject obj, string value) =>
        obj.SetValue(MarkdownProperty, value);

    private static void OnMarkdownChanged(DependencyObject d, DependencyPropertyChangedEventArgs e)
    {
        if (d is not TextBlock textBlock) return;

        var raw = e.NewValue as string ?? string.Empty;
        textBlock.Inlines.Clear();
        if (raw.Length == 0) return;

        var lines = raw.Replace("\r\n", "\n").Split('\n');
        for (int i = 0; i < lines.Length; i++)
        {
            if (i > 0) textBlock.Inlines.Add(new LineBreak());

            var line = lines[i];
            var trimmed = line.TrimStart();

            if (trimmed.StartsWith("### ", StringComparison.Ordinal) ||
                trimmed.StartsWith("## ", StringComparison.Ordinal) ||
                trimmed.StartsWith("# ", StringComparison.Ordinal))
            {
                int hashCount = 0;
                while (hashCount < trimmed.Length && trimmed[hashCount] == '#') hashCount++;
                var headingText = trimmed[hashCount..].Trim();

                textBlock.Inlines.Add(new Run
                {
                    Text = headingText,
                    FontSize = hashCount <= 2 ? 22 : 19,
                    FontWeight = FontWeights.SemiBold
                });
                continue;
            }

            if (trimmed.StartsWith("- ", StringComparison.Ordinal) ||
                trimmed.StartsWith("* ", StringComparison.Ordinal))
            {
                int indentSpaces = line.Length - trimmed.Length;
                string prefix = indentSpaces >= 2 ? "    ◦  " : "  •  ";
                textBlock.Inlines.Add(new Run { Text = prefix, FontWeight = FontWeights.SemiBold });
                AppendFormattedInlines(textBlock.Inlines, trimmed[2..]);
                continue;
            }

            AppendFormattedInlines(textBlock.Inlines, line);
        }
    }

    private static void AppendFormattedInlines(InlineCollection inlines, string text)
    {
        int lastIndex = 0;
        foreach (Match match in InlinePattern.Matches(text))
        {
            if (match.Index > lastIndex)
                inlines.Add(new Run { Text = text[lastIndex..match.Index] });

            string token = match.Value;
            if (token.StartsWith("**", StringComparison.Ordinal) &&
                token.EndsWith("**", StringComparison.Ordinal))
            {
                inlines.Add(new Run
                {
                    Text = token[2..^2],
                    FontWeight = FontWeights.SemiBold
                });
            }
            else if (token.StartsWith("*", StringComparison.Ordinal) &&
                     token.EndsWith("*", StringComparison.Ordinal))
            {
                inlines.Add(new Run
                {
                    Text = token[1..^1],
                    FontStyle = FontStyle.Italic
                });
            }
            else if (token.StartsWith("`", StringComparison.Ordinal) &&
                     token.EndsWith("`", StringComparison.Ordinal))
            {
                inlines.Add(new Run
                {
                    Text = token[1..^1],
                    FontFamily = new FontFamily("Cascadia Code, Consolas"),
                    FontSize = 15
                });
            }

            lastIndex = match.Index + match.Length;
        }

        if (lastIndex < text.Length)
            inlines.Add(new Run { Text = text[lastIndex..] });
    }
}
