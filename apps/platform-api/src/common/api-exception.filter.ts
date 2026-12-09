import {
  ArgumentsHost,
  Catch,
  ExceptionFilter,
  HttpException,
  HttpStatus,
} from '@nestjs/common';
import { createErrorEnvelope } from '@aqa/shared-types';
import type { Response } from 'express';

/**
 * Global NestJS exception filter guaranteeing that every HTTP error response
 * conforms to the standard `{ success: false, error: string }` API envelope
 * expected by Console Web and CLI/CI clients.
 */
@Catch()
export class ApiExceptionFilter implements ExceptionFilter {
  /**
   * Intercepts both NestJS `HttpException` instances (validation/404/400) and
   * unexpected runtime errors, preserving HTTP status codes while redacting
   * raw stack frames from JSON error responses.
   */
  public catch(exception: unknown, host: ArgumentsHost): void {
    const ctx = host.switchToHttp();
    const response = ctx.getResponse<Response>();

    // Never attempt to write a JSON error frame after SSE or file stream headers flushed
    if (response.headersSent) {
      return;
    }

    let status = HttpStatus.INTERNAL_SERVER_ERROR;
    let message = 'Internal server error';

    if (exception instanceof HttpException) {
      status = exception.getStatus();
      const res = exception.getResponse();
      if (typeof res === 'string') {
        message = res;
      } else if (res && typeof res === 'object') {
        // Flatten NestJS class-validator string[] error arrays into one readable message
        const obj = res as { message?: string | string[]; error?: string };
        if (Array.isArray(obj.message)) {
          message = obj.message.join('; ');
        } else if (typeof obj.message === 'string') {
          message = obj.message;
        } else if (typeof obj.error === 'string') {
          message = obj.error;
        }
      }
    } else if (exception instanceof Error) {
      message = exception.message;
    }

    response.status(status).json(createErrorEnvelope(message));
  }
}
