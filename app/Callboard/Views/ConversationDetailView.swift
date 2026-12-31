import CallboardKit
import SwiftUI

struct ConversationDetailView: View {
    let conversation: ConversationSummary
    let thread: ThreadState
    let machine: String?
    let attachmentSource: AttachmentSource
    let loadOlder: () -> Void
    let retry: () -> Void

    @State private var position = ScrollPosition(edge: .bottom)
    @State private var isAtBottom = true

    var body: some View {
        VStack(spacing: 0) {
            header
            Divider()
            messages
                .safeAreaInset(edge: .top, spacing: 0) {
                    if let error = thread.error { refreshFailure(error) }
                }
        }
    }

    private func refreshFailure(_ error: String) -> some View {
        HStack(alignment: .firstTextBaseline) {
            Label {
                Text("This conversation could not be \(thread.messages.isEmpty ? "loaded" : "refreshed"): \(error)")
                    .lineLimit(2)
                    .textSelection(.enabled)
                    .help(error)
            } icon: {
                Image(systemName: "exclamationmark.triangle.fill")
            }
            .foregroundStyle(.red)
            Spacer()
            if thread.refreshing {
                ProgressView()
                    .controlSize(.small)
                    .accessibilityLabel("Refreshing the conversation")
            }
            Button("Retry", action: retry)
                .disabled(thread.refreshing)
        }
        .font(.callout)
        .padding(.horizontal, 16)
        .padding(.vertical, 6)
        .background(.background)
        .overlay(alignment: .bottom) { Divider() }
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(verbatim: ListArrangement.title(of: conversation))
                .font(.title3.bold())
                .accessibilityAddTraits(.isHeader)
            if let description = conversation.description {
                Text(verbatim: description)
                    .font(.callout.weight(.thin))
                    .lineLimit(2)
                    .textSelection(.enabled)
                    .help(description)
            }
            Text(verbatim: subtitle)
                .font(.callout)
                .foregroundStyle(.secondary)
                .lineLimit(1)
            if let joining = conversation.joining {
                Text(verbatim: joining.label)
                    .font(.callout)
                    .foregroundStyle(.secondary)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 16)
        .padding(.vertical, 10)
    }

    private var subtitle: String {
        let members = conversation.members.joined(separator: ", ")
        return [machine, members, conversation.project].compactMap(\.self).joined(separator: " · ")
    }

    private var messages: some View {
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 14) {
                if thread.more, !thread.messages.isEmpty {
                    Button("Load Older Messages", action: loadOlder)
                        .disabled(thread.loading)
                        .frame(maxWidth: .infinity)
                }
                if let error = thread.olderError {
                    Text(verbatim: error)
                        .font(.caption)
                        .foregroundStyle(.red)
                        .textSelection(.enabled)
                }
                ForEach(thread.messages) { message in
                    MessageView(
                        message: message,
                        quote: Formatting.replyQuote(for: message, in: thread.messages),
                        attachmentSource: attachmentSource
                    )
                }
            }
            .padding(16)
        }
        .defaultScrollAnchor(.bottom)
        .scrollPosition($position)
        .onScrollGeometryChange(for: Bool.self) { geometry in
            geometry.visibleRect.maxY >= geometry.contentSize.height - 24
        } action: { _, atBottom in
            isAtBottom = atBottom
        }
        .onChange(of: thread.messages.last?.id) {
            if isAtBottom {
                position.scrollTo(edge: .bottom)
            }
        }
        .overlay {
            if thread.loading, thread.messages.isEmpty {
                ProgressView()
            }
        }
    }
}
